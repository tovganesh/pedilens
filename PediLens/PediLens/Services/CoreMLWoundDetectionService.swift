//
//  CoreMLWoundDetectionService.swift
//  PediLens
//
//  Service for detecting wound boundaries in images using a two-stage CoreML & Vision pipeline:
//    Stage 1 (WoundDetector): Permissive anchor-free FPN detector identifies actual DFU/wound ROIs
//                             and suppresses non-wound background false positives.
//    Stage 2 (WoundSegmentation): U-Net++ / EfficientNet-B2 boundary tracer segments pixel-accurate
//                                 contours exclusively inside each identified ROI crop.
//
//  Falls back to single-model coarse+refine segmentation if only WoundSegmentation is bundled,
//  and to heuristic CV analysis only if no CoreML models are available.
//

import Foundation
import UIKit
import Vision
import CoreML
import CoreGraphics

/// Concrete implementation of WoundDetectionService using a two-stage CoreML & Vision pipeline
class CoreMLWoundDetectionService: WoundDetectionServiceProtocol {

    // MARK: - Properties

    /// Stage-1 CoreML ROI detector (`WoundDetector.mlmodelc`)
    private var detectorModel: VNCoreMLModel?

    /// Stage-2 CoreML pixel-accurate segmentation model (`WoundSegmentation.mlmodelc`)
    private var woundModel: VNCoreMLModel?

    /// Minimum Stage-1 confidence score to accept a DFU / wound ROI proposal
    private let detectorConfidenceThreshold: Float = 0.35

    /// IoU threshold for Stage-1 Non-Maximum Suppression
    private let detectorNmsIoUThreshold: Float = 0.45

    /// Maximum number of ROI proposals evaluated in Stage 2
    private let maxDetectedWounds: Int = 8

    /// Confidence threshold for Stage-2 binary segmentation mask
    private let segmentationThreshold: Float = 0.50

    /// Minimum contour area in mask pixels to be considered a wound (suppresses micro-noise)
    private let minimumWoundAreaPixels: CGFloat = 80.0

    /// Minimum contour area in Stage-2 ROI mask pixels (tighter crops allow smaller true ulcers)
    private let minimumROIWoundAreaPixels: CGFloat = 45.0

    /// Douglas-Peucker simplification tolerance in mask pixels.
    /// Applied before scaling to image space so it removes staircase jaggies
    /// without eroding real shape detail, independent of mask resolution.
    private let maskSimplificationTolerance: CGFloat = 0.5

    /// Crop side relative to the wound's larger dimension (`2.8×` matches Stage-2 ROI training)
    private let refinementCropMargin: CGFloat = 2.8

    // MARK: - Initialization

    init() {
        setupModel()
    }

    // MARK: - Model Setup

    private func setupModel() {
        // Load Stage-1 ROI Detector (optional: enables 2-stage DFU detection)
        if let detectorURL = Bundle.main.url(forResource: "WoundDetector", withExtension: "mlmodelc") {
            do {
                let mlModel = try MLModel(contentsOf: detectorURL)
                detectorModel = try VNCoreMLModel(for: mlModel)
                print("✅ Stage-1 CoreML WoundDetector loaded successfully")
            } catch {
                print("⚠️ Failed to load WoundDetector.mlmodelc: \(error.localizedDescription)")
                detectorModel = nil
            }
        } else {
            print("ℹ️ WoundDetector.mlmodelc not found in bundle; will use single-stage segmentation")
            detectorModel = nil
        }

        // Load Stage-2 Pixel-Accurate Boundary Segmenter
        if let modelURL = Bundle.main.url(forResource: "WoundSegmentation", withExtension: "mlmodelc") {
            do {
                let mlModel = try MLModel(contentsOf: modelURL)
                woundModel = try VNCoreMLModel(for: mlModel)
                print("✅ Stage-2 CoreML WoundSegmentation loaded successfully")
            } catch {
                print("⚠️ Failed to load WoundSegmentation.mlmodelc: \(error.localizedDescription)")
                woundModel = nil
            }
        } else {
            print("⚠️ WoundSegmentation.mlmodelc not found in bundle, using algorithmic fallback")
            woundModel = nil
        }
    }

    // MARK: - Public Methods

    /// Detects the primary wound boundary in an image
    func detectWoundBoundary(in image: UIImage, calibration: MeasurementCalibration?) async throws -> WoundBoundary {
        let boundaries = try await detectMultipleWoundBoundaries(in: image, calibration: calibration)
        guard let primary = boundaries.first else {
            throw WoundDetectionError.noContoursFound
        }
        return primary
    }

    /// Detects all distinct wound boundaries in an image
    func detectMultipleWoundBoundaries(in image: UIImage, calibration: MeasurementCalibration?) async throws -> [WoundBoundary] {
        // Check cache first
        let cacheKey = "wound_multi_\(image.hashValue)"
        if let cachedBoundaries = PerformanceOptimizer.shared.getCachedMultipleDetections(for: cacheKey) {
            print("✅ Returning cached multi-wound boundaries")
            return cachedBoundaries
        }

        // Boundaries are expressed in `image.size` (display orientation), but `cgImage`
        // holds the raw sensor-oriented pixels. Normalize so both agree before analysis.
        let orientedImage = image.orientationNormalized()
        guard let cgImage = orientedImage.cgImage else {
            throw WoundDetectionError.invalidImage
        }

        let startTime = CFAbsoluteTimeGetCurrent()

        // Preferred Path: Two-Stage CoreML Pipeline (Stage-1 DFU ROI Detector -> Stage-2 Crop Segmenter)
        if let detector = detectorModel, let segmenter = woundModel {
            do {
                let rois = try await detectWoundROIs(
                    cgImage: cgImage,
                    imageSize: orientedImage.size,
                    detectorModel: detector
                )

                var boundaries: [WoundBoundary] = []
                for roi in rois {
                    if let boundary = await segmentWoundInROI(
                        roi,
                        cgImage: cgImage,
                        imageSize: orientedImage.size,
                        woundIndex: boundaries.count,
                        model: segmenter
                    ) {
                        boundaries.append(boundary)
                    }
                }

                boundaries = WoundDetectionGeometry.deduplicate(boundaries, iouThreshold: 0.65)
                guard !boundaries.isEmpty else {
                    throw WoundDetectionError.noContoursFound
                }

                // Re-number wounds sequentially after deduplication
                boundaries = boundaries.enumerated().map { idx, b in
                    WoundBoundary(
                        id: b.id,
                        woundNumber: idx + 1,
                        points: b.points,
                        confidence: b.confidence,
                        boundingBox: b.boundingBox,
                        detectionMethod: b.detectionMethod,
                        label: "Wound #\(idx + 1)",
                        colorHex: AnnotatedWound.colorPalette[idx % AnnotatedWound.colorPalette.count]
                    )
                }

                PerformanceOptimizer.shared.cacheMultipleDetections(boundaries, for: cacheKey)
                let executionTime = CFAbsoluteTimeGetCurrent() - startTime
                print("⏱️ Two-stage CoreML DFU detection completed in \(String(format: "%.3f", executionTime))s, found \(boundaries.count) wound(s)")
                return boundaries
            } catch WoundDetectionError.noContoursFound {
                // Stage 1/2 ran cleanly and found no wound. Don't fall back to full-frame
                // segmentation: that would bypass Stage 1's rejection of healthy skin, and
                // end-to-end evaluation (ml_training/evaluate_pipeline.py) showed it recovers
                // only ~0.4% of test images. The user can trace the wound manually.
                throw WoundDetectionError.noContoursFound
            } catch {
                print("⚠️ Two-stage CoreML pipeline failed: \(error.localizedDescription), trying single-stage fallback")
            }
        }

        // Single-Model Fallback (detector missing or failed): full-frame segmentation + 2.8x ROI refinement
        if let model = woundModel {
            do {
                let output = try await performVisionRequest(cgImage: cgImage, model: model)
                let coarseBoundaries = try processMultiWoundSegmentationOutput(output, originalImage: orientedImage)
                let boundaries = await refineBoundaries(coarseBoundaries, cgImage: cgImage, imageSize: orientedImage.size, model: model)

                PerformanceOptimizer.shared.cacheMultipleDetections(boundaries, for: cacheKey)

                let executionTime = CFAbsoluteTimeGetCurrent() - startTime
                print("⏱️ Single-stage CoreML detection completed in \(String(format: "%.3f", executionTime))s, found \(boundaries.count) wound(s)")

                return boundaries
            } catch WoundDetectionError.noContoursFound {
                throw WoundDetectionError.noContoursFound
            } catch {
                print("⚠️ CoreML Vision request failed: \(error.localizedDescription), falling back to algorithmic detection")
            }
        }

        // Algorithmic multi-wound detection fallback (when no CoreML model is bundled)
        print("ℹ️ Using heuristic color-based wound detection")
        let boundaries = try await detectMultipleBoundariesAlgorithmically(in: orientedImage, cgImage: cgImage)
        PerformanceOptimizer.shared.cacheMultipleDetections(boundaries, for: cacheKey)
        return boundaries
    }

    /// Refines an existing boundary with user adjustments
    func refineDetection(_ boundary: WoundBoundary, with userAdjustments: [CGPoint]) -> WoundBoundary {
        WoundDetectionService().refineDetection(boundary, with: userAdjustments)
    }

    // MARK: - Stage 1: DFU ROI Detection

    private struct DetectedROI {
        let rect: CGRect        // Image-space bounding box (in points)
        let confidence: Float   // Stage-1 wound probability [0, 1]
    }

    private func detectWoundROIs(
        cgImage: CGImage,
        imageSize: CGSize,
        detectorModel: VNCoreMLModel
    ) async throws -> [DetectedROI] {
        let multiArray = try await performDetectorVisionRequest(cgImage: cgImage, model: detectorModel)
        let proposals = try WoundDetectionGeometry.parseDetectorOutput(
            multiArray,
            confidenceThreshold: detectorConfidenceThreshold
        )

        guard !proposals.isEmpty else {
            throw WoundDetectionError.noContoursFound
        }

        let kept = WoundDetectionGeometry.nonMaximumSuppression(proposals, iouThreshold: detectorNmsIoUThreshold)
            .prefix(maxDetectedWounds)

        return kept.map { proposal in
            let r = proposal.normalizedRect
            let rectInPoints = CGRect(
                x: r.origin.x * imageSize.width,
                y: r.origin.y * imageSize.height,
                width: r.width * imageSize.width,
                height: r.height * imageSize.height
            )
            return DetectedROI(rect: rectInPoints, confidence: proposal.confidence)
        }
    }

    private func performDetectorVisionRequest(cgImage: CGImage, model: VNCoreMLModel) async throws -> MLMultiArray {
        try await withCheckedThrowingContinuation { continuation in
            let request = VNCoreMLRequest(model: model) { request, error in
                if let error = error {
                    continuation.resume(throwing: error)
                    return
                }
                if let multiArray = (request.results?.first as? VNCoreMLFeatureValueObservation)?
                    .featureValue.multiArrayValue {
                    continuation.resume(returning: multiArray)
                } else {
                    continuation.resume(throwing: WoundDetectionError.detectionFailed)
                }
            }
            // Stage 1 was trained with direct square resize (no letterboxing)
            request.imageCropAndScaleOption = .scaleFill

            let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
            do {
                try handler.perform([request])
            } catch {
                continuation.resume(throwing: error)
            }
        }
    }

    // MARK: - Stage 2: ROI Pixel-Accurate Segmentation

    private func segmentWoundInROI(
        _ roi: DetectedROI,
        cgImage: CGImage,
        imageSize: CGSize,
        woundIndex: Int,
        model: VNCoreMLModel
    ) async -> WoundBoundary? {
        guard imageSize.width > 0, imageSize.height > 0 else { return nil }

        // If the traced wound runs off an interior crop edge, Stage 1 under-sized the box and the
        // outline (and therefore the area) would be silently truncated. Retry once with a crop
        // twice as wide; if it is still truncated, drop it rather than report a clipped wound.
        var margin = refinementCropMargin
        for attempt in 0..<2 {
            guard let result = await segmentROICrop(
                roi, cgImage: cgImage, imageSize: imageSize, cropMargin: margin, model: model
            ) else {
                return nil
            }
            if !result.isTruncated {
                return makeTwoStageBoundary(
                    points: result.points,
                    roiConfidence: roi.confidence,
                    maskConfidence: result.confidence,
                    woundIndex: woundIndex
                )
            }
            if result.cropCoversFullDimension || attempt == 1 {
                print("⚠️ Discarding ROI outline: wound extends past the largest available crop")
                return nil
            }
            margin *= 2
        }
        return nil
    }

    private struct ROICropResult {
        let points: [CGPoint]
        let confidence: Float
        let isTruncated: Bool
        let cropCoversFullDimension: Bool
    }

    private func segmentROICrop(
        _ roi: DetectedROI,
        cgImage: CGImage,
        imageSize: CGSize,
        cropMargin: CGFloat,
        model: VNCoreMLModel
    ) async -> ROICropResult? {
        let pixelsPerPoint = CGFloat(cgImage.width) / imageSize.width
        let imageWidth = CGFloat(cgImage.width)
        let imageHeight = CGFloat(cgImage.height)

        // Square crop scaled around the Stage-1 DFU box, clamped cleanly to image bounds
        let roiPixels = CGRect(
            x: roi.rect.minX * pixelsPerPoint,
            y: roi.rect.minY * pixelsPerPoint,
            width: roi.rect.width * pixelsPerPoint,
            height: roi.rect.height * pixelsPerPoint
        )
        let cropRect = WoundDetectionGeometry.squareCropRect(
            around: roiPixels,
            margin: cropMargin,
            imageWidth: imageWidth,
            imageHeight: imageHeight
        )

        guard let crop = cgImage.cropping(to: cropRect),
              let output = try? await performVisionRequest(cgImage: crop, model: model),
              let maskWidth = output.mask.first?.count, maskWidth > 0 else {
            return nil
        }

        let maskHeight = output.mask.count
        let maskToPoints = CGSize(
            width: cropRect.width / CGFloat(maskWidth) / pixelsPerPoint,
            height: cropRect.height / CGFloat(maskHeight) / pixelsPerPoint
        )
        let cropOriginPoints = CGPoint(
            x: cropRect.minX / pixelsPerPoint,
            y: cropRect.minY / pixelsPerPoint
        )

        // Expanded ROI tolerance to handle slight Stage-1 box offsets
        let searchRect = roi.rect.insetBy(
            dx: -roi.rect.width * 0.25,
            dy: -roi.rect.height * 0.25
        )

        let components = findConnectedComponents(in: output.mask).filter { component in
            guard component.pixelCount >= Int(minimumROIWoundAreaPixels) else { return false }
            let sum = component.pixels.reduce(CGPoint.zero) { CGPoint(x: $0.x + $1.x, y: $0.y + $1.y) }
            let centroid = CGPoint(
                x: cropOriginPoints.x + (sum.x / CGFloat(component.pixelCount) + 0.5) * maskToPoints.width,
                y: cropOriginPoints.y + (sum.y / CGFloat(component.pixelCount) + 0.5) * maskToPoints.height
            )
            return searchRect.contains(centroid)
        }

        guard let bestComponent = components.max(by: { $0.pixelCount < $1.pixelCount }) else {
            return nil
        }

        let isTruncated = WoundDetectionGeometry.touchesInteriorCropEdge(
            pixels: bestComponent.pixels,
            maskWidth: maskWidth,
            maskHeight: maskHeight,
            cropRect: cropRect,
            imageWidth: imageWidth,
            imageHeight: imageHeight
        )

        let rawContour = extractContour(for: bestComponent)
        guard rawContour.count >= 3 else { return nil }

        let simplified = douglasPeucker(points: rawContour, tolerance: maskSimplificationTolerance).map { pt in
            CGPoint(
                x: min(imageSize.width, max(0, cropOriginPoints.x + pt.x * maskToPoints.width)),
                y: min(imageSize.height, max(0, cropOriginPoints.y + pt.y * maskToPoints.height))
            )
        }
        guard simplified.count >= 3 else { return nil }

        return ROICropResult(
            points: simplified,
            confidence: output.meanProbability(of: bestComponent.pixels),
            isTruncated: isTruncated,
            cropCoversFullDimension: cropRect.width >= min(imageWidth, imageHeight)
        )
    }

    private func makeTwoStageBoundary(
        points: [CGPoint],
        roiConfidence: Float,
        maskConfidence: Float,
        woundIndex: Int
    ) -> WoundBoundary {
        let blendedConfidence = min(0.99, max(0.0, 0.4 * roiConfidence + 0.6 * maskConfidence))
        return WoundBoundary(
            id: UUID(),
            woundNumber: woundIndex + 1,
            points: points,
            confidence: blendedConfidence,
            boundingBox: calculateBoundingBox(for: points),
            detectionMethod: .automatic(modelVersion: "CoreML-2Stage-2.0"),
            label: "Wound #\(woundIndex + 1)",
            colorHex: AnnotatedWound.colorPalette[woundIndex % AnnotatedWound.colorPalette.count]
        )
    }

    // MARK: - Single-Stage Segmentation Processing & Refinement (Legacy Fallback)

    /// Processes segmentation mask into multiple distinct wound boundaries
    private func processMultiWoundSegmentationOutput(
        _ output: ModelSegmentationOutput,
        originalImage: UIImage
    ) throws -> [WoundBoundary] {
        let imageSize = originalImage.size
        let mask = output.mask
        let maskHeight = mask.count
        guard maskHeight > 0 else { throw WoundDetectionError.noContoursFound }
        let maskWidth = mask[0].count

        let components = findConnectedComponents(in: mask)
        guard !components.isEmpty else {
            throw WoundDetectionError.noContoursFound
        }

        var boundaries: [WoundBoundary] = []
        let scaleX = imageSize.width / CGFloat(maskWidth)
        let scaleY = imageSize.height / CGFloat(maskHeight)

        for (index, component) in components.enumerated() {
            guard component.pixelCount >= Int(minimumWoundAreaPixels) else { continue }

            let rawContour = extractContour(for: component)
            guard rawContour.count >= 3 else { continue }

            if touchesFrameEdge(contour: rawContour, maskWidth: maskWidth, maskHeight: maskHeight, margin: 4) {
                continue
            }

            let simplified = douglasPeucker(points: rawContour, tolerance: maskSimplificationTolerance)
                .map { pt in CGPoint(x: pt.x * scaleX, y: pt.y * scaleY) }
            guard simplified.count >= 3 else { continue }

            let boundingBox = calculateBoundingBox(for: simplified)
            let colorHex = AnnotatedWound.colorPalette[index % AnnotatedWound.colorPalette.count]

            let boundary = WoundBoundary(
                id: UUID(),
                woundNumber: boundaries.count + 1,
                points: simplified,
                confidence: output.meanProbability(of: component.pixels),
                boundingBox: boundingBox,
                detectionMethod: .automatic(modelVersion: "CoreML-FullFrame-2.0"),
                label: "Wound #\(boundaries.count + 1)",
                colorHex: colorHex
            )
            boundaries.append(boundary)
        }

        guard !boundaries.isEmpty else {
            throw WoundDetectionError.noContoursFound
        }

        return boundaries
    }

    private func refineBoundaries(
        _ boundaries: [WoundBoundary],
        cgImage: CGImage,
        imageSize: CGSize,
        model: VNCoreMLModel
    ) async -> [WoundBoundary] {
        var refined: [WoundBoundary] = []
        for boundary in boundaries {
            if let improved = await refineBoundary(boundary, cgImage: cgImage, imageSize: imageSize, model: model) {
                refined.append(improved)
            } else {
                refined.append(boundary)
            }
        }
        return refined
    }

    private func refineBoundary(
        _ boundary: WoundBoundary,
        cgImage: CGImage,
        imageSize: CGSize,
        model: VNCoreMLModel
    ) async -> WoundBoundary? {
        guard imageSize.width > 0, imageSize.height > 0 else { return nil }

        let pixelsPerPoint = CGFloat(cgImage.width) / imageSize.width
        let box = boundary.boundingBox
        let imageWidth = CGFloat(cgImage.width)
        let imageHeight = CGFloat(cgImage.height)

        let side = (max(box.width, box.height) * refinementCropMargin * pixelsPerPoint).rounded(.up)
        guard side >= 16, side < min(imageWidth, imageHeight) * 0.8 else {
            return nil
        }
        let originX = min(max(0, box.midX * pixelsPerPoint - side / 2), imageWidth - side).rounded(.down)
        let originY = min(max(0, box.midY * pixelsPerPoint - side / 2), imageHeight - side).rounded(.down)
        let cropRect = CGRect(x: originX, y: originY, width: side, height: side)

        guard let crop = cgImage.cropping(to: cropRect),
              let output = try? await performVisionRequest(cgImage: crop, model: model),
              let maskWidth = output.mask.first?.count, maskWidth > 0 else {
            return nil
        }
        let maskHeight = output.mask.count
        let maskToPoints = CGSize(
            width: cropRect.width / CGFloat(maskWidth) / pixelsPerPoint,
            height: cropRect.height / CGFloat(maskHeight) / pixelsPerPoint
        )
        let cropOriginPoints = CGPoint(x: cropRect.minX / pixelsPerPoint, y: cropRect.minY / pixelsPerPoint)

        let candidates = findConnectedComponents(in: output.mask).filter { component in
            guard component.pixelCount >= Int(minimumWoundAreaPixels) else { return false }
            let centroid = component.pixels.reduce(CGPoint.zero) { CGPoint(x: $0.x + $1.x, y: $0.y + $1.y) }
            let center = CGPoint(
                x: cropOriginPoints.x + (centroid.x / CGFloat(component.pixelCount) + 0.5) * maskToPoints.width,
                y: cropOriginPoints.y + (centroid.y / CGFloat(component.pixelCount) + 0.5) * maskToPoints.height
            )
            return box.contains(center)
        }
        guard let component = candidates.max(by: { $0.pixelCount < $1.pixelCount }) else { return nil }

        let contour = extractContour(for: component)
        guard contour.count >= 3,
              !touchesFrameEdge(contour: contour, maskWidth: maskWidth, maskHeight: maskHeight, margin: 2) else {
            return nil
        }

        let points = douglasPeucker(points: contour, tolerance: maskSimplificationTolerance).map { point in
            CGPoint(
                x: cropOriginPoints.x + point.x * maskToPoints.width,
                y: cropOriginPoints.y + point.y * maskToPoints.height
            )
        }
        guard points.count >= 3 else { return nil }

        let coarseArea = polygonArea(boundary.points)
        let refinedArea = polygonArea(points)
        guard coarseArea > 0, (0.5...2.0).contains(refinedArea / coarseArea) else {
            print("⚠️ Discarding refined outline for wound #\(boundary.woundNumber): area ratio \(String(format: "%.2f", refinedArea / max(coarseArea, 1)))")
            return nil
        }

        return WoundBoundary(
            id: boundary.id,
            woundNumber: boundary.woundNumber,
            points: points,
            confidence: output.meanProbability(of: component.pixels),
            boundingBox: calculateBoundingBox(for: points),
            detectionMethod: boundary.detectionMethod,
            label: boundary.label,
            colorHex: boundary.colorHex
        )
    }

    private func polygonArea(_ points: [CGPoint]) -> CGFloat {
        guard points.count >= 3 else { return 0 }
        var sum: CGFloat = 0
        for i in 0..<points.count {
            let a = points[i], b = points[(i + 1) % points.count]
            sum += a.x * b.y - b.x * a.y
        }
        return abs(sum) / 2
    }

    // MARK: - Algorithmic Multi-Wound Detection Fallback

    private func detectMultipleBoundariesAlgorithmically(
        in image: UIImage,
        cgImage: CGImage
    ) async throws -> [WoundBoundary] {
        return try await withCheckedThrowingContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                do {
                    let boundaries = try self.analyzeImageForWoundRegions(cgImage: cgImage, imageSize: image.size)
                    continuation.resume(returning: boundaries)
                } catch {
                    continuation.resume(throwing: error)
                }
            }
        }
    }

    private func analyzeImageForWoundRegions(cgImage: CGImage, imageSize: CGSize) throws -> [WoundBoundary] {
        let width = cgImage.width
        let height = cgImage.height

        let maxDim: CGFloat = 512.0
        let scale = min(1.0, maxDim / max(CGFloat(width), CGFloat(height)))
        let targetW = max(32, Int(CGFloat(width) * scale))
        let targetH = max(32, Int(CGFloat(height) * scale))

        guard let colorSpace = CGColorSpace(name: CGColorSpace.sRGB) else {
            throw WoundDetectionError.invalidImage
        }

        var pixelData = [UInt8](repeating: 0, count: targetW * targetH * 4)
        guard let context = CGContext(
            data: &pixelData,
            width: targetW,
            height: targetH,
            bitsPerComponent: 8,
            bytesPerRow: targetW * 4,
            space: colorSpace,
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else {
            throw WoundDetectionError.detectionFailed
        }

        context.draw(cgImage, in: CGRect(x: 0, y: 0, width: targetW, height: targetH))

        var woundMask = Array(repeating: Array(repeating: false, count: targetW), count: targetH)
        let edgeMarginX = max(4, Int(Double(targetW) * 0.035))
        let edgeMarginY = max(4, Int(Double(targetH) * 0.035))

        for y in edgeMarginY..<(targetH - edgeMarginY) {
            for x in edgeMarginX..<(targetW - edgeMarginX) {
                let offset = (y * targetW + x) * 4
                let r = Float(pixelData[offset])
                let g = Float(pixelData[offset + 1])
                let b = Float(pixelData[offset + 2])

                let luminance = 0.299 * r + 0.587 * g + 0.114 * b
                guard luminance > 35 && luminance < 245 else { continue }

                let isErythematous = (r > 75) && (r - g > 25) && (r - b > 30) && (r / max(1.0, (g + b) * 0.5) > 1.35)
                let isSlough = (r > 130) && (g > 105) && (b < 100) && (r - b > 45) && (abs(r - g) < 55)
                let isDeepCrater = (r > 55) && (r < 140) && (r - g > 18) && (r - b > 18) && (luminance < 110)

                if isErythematous || isSlough || isDeepCrater {
                    woundMask[y][x] = true
                }
            }
        }

        let components = findConnectedComponents(in: woundMask)
        let minCompPixels = max(35, Int(Double(targetW * targetH) * 0.0003))
        let sorted = components.filter { $0.pixelCount >= minCompPixels }.sorted { $0.pixelCount > $1.pixelCount }

        var boundaries: [WoundBoundary] = []
        let scaleBackX = imageSize.width / CGFloat(targetW)
        let scaleBackY = imageSize.height / CGFloat(targetH)

        for (idx, comp) in sorted.prefix(6).enumerated() {
            let contour = extractContour(for: comp)
            guard contour.count >= 3 else { continue }

            if touchesFrameEdge(contour: contour, maskWidth: targetW, maskHeight: targetH, margin: 4) {
                continue
            }

            let simplified = douglasPeucker(points: contour, tolerance: maskSimplificationTolerance)
                .map { pt in CGPoint(x: pt.x * scaleBackX, y: pt.y * scaleBackY) }
            guard simplified.count >= 3 else { continue }

            let bbox = calculateBoundingBox(for: simplified)
            let colorHex = AnnotatedWound.colorPalette[idx % AnnotatedWound.colorPalette.count]
            let woundNumber = boundaries.count + 1
            let boundary = WoundBoundary(
                id: UUID(),
                woundNumber: woundNumber,
                points: simplified,
                confidence: Float(comp.confidence),
                boundingBox: bbox,
                detectionMethod: .automatic(modelVersion: "Heuristic-CV-2.0"),
                label: "Wound #\(woundNumber)",
                colorHex: colorHex
            )
            boundaries.append(boundary)
        }

        guard !boundaries.isEmpty else {
            throw WoundDetectionError.noContoursFound
        }

        return boundaries
    }

    // MARK: - Frame Edge Filtering

    private func touchesFrameEdge(contour: [CGPoint], maskWidth: Int, maskHeight: Int, margin: Int) -> Bool {
        let m = CGFloat(margin)
        let w = CGFloat(maskWidth) - m
        let h = CGFloat(maskHeight) - m
        return contour.contains { pt in
            pt.x <= m || pt.x >= w || pt.y <= m || pt.y >= h
        }
    }

    // MARK: - Connected Component Analysis

    private struct Component {
        var pixels: [CGPoint]
        var pixelCount: Int { pixels.count }
        var confidence: Double
    }

    private func findConnectedComponents(in mask: [[Bool]]) -> [Component] {
        let height = mask.count
        guard height > 0 else { return [] }
        let width = mask[0].count

        var visited = Array(repeating: Array(repeating: false, count: width), count: height)
        var components: [Component] = []

        for y in 0..<height {
            for x in 0..<width {
                if mask[y][x] && !visited[y][x] {
                    var compPixels: [CGPoint] = []
                    var queue: [(Int, Int)] = [(x, y)]
                    var head = 0
                    visited[y][x] = true

                    while head < queue.count {
                        let (cx, cy) = queue[head]
                        head += 1
                        compPixels.append(CGPoint(x: cx, y: cy))

                        let neighbors = [
                            (cx + 1, cy), (cx - 1, cy),
                            (cx, cy + 1), (cx, cy - 1)
                        ]

                        for (nx, ny) in neighbors {
                            if nx >= 0 && nx < width && ny >= 0 && ny < height {
                                if mask[ny][nx] && !visited[ny][nx] {
                                    visited[ny][nx] = true
                                    queue.append((nx, ny))
                                }
                            }
                        }
                    }

                    if compPixels.count >= 20 {
                        let conf = min(0.96, 0.70 + Double(compPixels.count) / Double(width * height) * 5.0)
                        components.append(Component(pixels: compPixels, confidence: conf))
                    }
                }
            }
        }

        return components
    }

    // MARK: - Contour Extraction & Simplification

    private func extractContour(for component: Component) -> [CGPoint] {
        guard !component.pixels.isEmpty else { return [] }

        var minX = Int.max, minY = Int.max, maxX = Int.min, maxY = Int.min
        for pt in component.pixels {
            minX = min(minX, Int(pt.x)); maxX = max(maxX, Int(pt.x))
            minY = min(minY, Int(pt.y)); maxY = max(maxY, Int(pt.y))
        }
        let originX = minX - 1
        let originY = minY - 1
        let gridW = maxX - minX + 3
        let gridH = maxY - minY + 3
        var grid = [Bool](repeating: false, count: gridW * gridH)
        for pt in component.pixels {
            grid[(Int(pt.y) - originY) * gridW + (Int(pt.x) - originX)] = true
        }
        func inside(_ x: Int, _ y: Int) -> Bool {
            x >= 0 && x < gridW && y >= 0 && y < gridH && grid[y * gridW + x]
        }

        guard let startIndex = grid.firstIndex(of: true) else { return [] }
        let startX = startIndex % gridW
        let startY = startIndex / gridW

        let stepX = [1, 0, -1, 0]
        let stepY = [0, 1, 0, -1]

        var vx = startX, vy = startY, dir = 0
        var contour: [CGPoint] = []
        let maxSteps = 4 * (gridW + 1) * (gridH + 1)

        for _ in 0..<maxSteps {
            contour.append(CGPoint(
                x: CGFloat(vx + originX) + CGFloat(stepX[dir]) * 0.5,
                y: CGFloat(vy + originY) + CGFloat(stepY[dir]) * 0.5
            ))
            vx += stepX[dir]
            vy += stepY[dir]

            let aheadLeft: Bool
            let aheadRight: Bool
            switch dir {
            case 0: aheadLeft = inside(vx, vy - 1); aheadRight = inside(vx, vy)
            case 1: aheadLeft = inside(vx, vy); aheadRight = inside(vx - 1, vy)
            case 2: aheadLeft = inside(vx - 1, vy); aheadRight = inside(vx - 1, vy - 1)
            default: aheadLeft = inside(vx - 1, vy - 1); aheadRight = inside(vx, vy - 1)
            }

            if !aheadRight {
                dir = (dir + 1) % 4
            } else if aheadLeft {
                dir = (dir + 3) % 4
            }

            if vx == startX && vy == startY && dir == 0 {
                break
            }
        }

        return contour
    }

    private func douglasPeucker(points: [CGPoint], tolerance: CGFloat) -> [CGPoint] {
        guard points.count > 2 else { return points }

        var maxDistance: CGFloat = 0
        var maxIndex = 0
        let first = points.first!
        let last = points.last!

        for i in 1..<(points.count - 1) {
            let dist = perpendicularDistance(point: points[i], lineStart: first, lineEnd: last)
            if dist > maxDistance {
                maxDistance = dist
                maxIndex = i
            }
        }

        if maxDistance > tolerance {
            let left = douglasPeucker(points: Array(points[0...maxIndex]), tolerance: tolerance)
            let right = douglasPeucker(points: Array(points[maxIndex..<points.count]), tolerance: tolerance)
            return left + right.dropFirst()
        } else {
            return [first, last]
        }
    }

    private func perpendicularDistance(point: CGPoint, lineStart: CGPoint, lineEnd: CGPoint) -> CGFloat {
        let dx = lineEnd.x - lineStart.x
        let dy = lineEnd.y - lineStart.y
        if dx == 0 && dy == 0 {
            return hypot(point.x - lineStart.x, point.y - lineStart.y)
        }
        let num = abs(dy * point.x - dx * point.y + lineEnd.x * lineStart.y - lineEnd.y * lineStart.x)
        let den = hypot(dx, dy)
        return num / den
    }

    private func calculateBoundingBox(for points: [CGPoint]) -> CGRect {
        guard let first = points.first else { return .zero }
        var minX = first.x, maxX = first.x
        var minY = first.y, maxY = first.y
        for p in points {
            minX = min(minX, p.x)
            maxX = max(maxX, p.x)
            minY = min(minY, p.y)
            maxY = max(maxY, p.y)
        }
        return CGRect(x: minX, y: minY, width: max(1.0, maxX - minX), height: max(1.0, maxY - minY))
    }

    // MARK: - Vision & CoreML Helpers

    private func performVisionRequest(cgImage: CGImage, model: VNCoreMLModel) async throws -> ModelSegmentationOutput {
        return try await withCheckedThrowingContinuation { continuation in
            let request = VNCoreMLRequest(model: model) { request, error in
                if let error = error {
                    print("❌ Vision request error: \(error.localizedDescription)")
                    continuation.resume(throwing: error)
                    return
                }

                do {
                    if let multiArray = (request.results?.first as? VNCoreMLFeatureValueObservation)?
                        .featureValue.multiArrayValue {
                        continuation.resume(returning: try self.extractSegmentationOutput(from: multiArray))
                    } else if let pixelBuffer = (request.results?.first as? VNPixelBufferObservation)?.pixelBuffer {
                        continuation.resume(returning: try self.extractSegmentationOutput(from: pixelBuffer))
                    } else {
                        print("❌ Unexpected CoreML result type: \(String(describing: request.results?.first))")
                        continuation.resume(throwing: WoundDetectionError.detectionFailed)
                    }
                } catch {
                    continuation.resume(throwing: error)
                }
            }

            request.imageCropAndScaleOption = .scaleFill

            let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
            do {
                try handler.perform([request])
            } catch {
                continuation.resume(throwing: error)
            }
        }
    }

    private struct ModelSegmentationOutput {
        let mask: [[Bool]]
        /// Row-major per-pixel wound probabilities, kept so confidence can be scored per component
        let probabilities: [Float]
        let width: Int

        /// Mean wound probability over a component's pixels (not the whole mask), so a confident
        /// neighbouring wound cannot inflate the confidence of a faint one.
        func meanProbability(of pixels: [CGPoint]) -> Float {
            guard !pixels.isEmpty else { return 0 }
            let sum = pixels.reduce(Float(0)) { $0 + probabilities[Int($1.y) * width + Int($1.x)] }
            return sum / Float(pixels.count)
        }
    }

    private func buildSegmentationOutput(width: Int, height: Int, probability: (Int, Int) -> Float) -> ModelSegmentationOutput {
        var mask = Array(repeating: Array(repeating: false, count: width), count: height)
        var probabilities = [Float](repeating: 0, count: width * height)

        for y in 0..<height {
            for x in 0..<width {
                let p = probability(x, y)
                probabilities[y * width + x] = p
                if p >= segmentationThreshold {
                    mask[y][x] = true
                }
            }
        }

        return ModelSegmentationOutput(mask: mask, probabilities: probabilities, width: width)
    }

    /// Reads a segmentation probability map from a MultiArray output.
    /// Accepts NHWC [1, H, W, 1], NCHW [1, 1, H, W], or [H, W], handling Float32/Float16/Double.
    private func extractSegmentationOutput(from multiArray: MLMultiArray) throws -> ModelSegmentationOutput {
        let shape = multiArray.shape.map { $0.intValue }
        let strides = multiArray.strides.map { $0.intValue }
        let spatialDims = shape.indices.filter { shape[$0] > 1 }
        guard spatialDims.count == 2 else {
            print("❌ Unsupported segmentation output shape: \(shape)")
            throw WoundDetectionError.detectionFailed
        }

        let height = shape[spatialDims[0]]
        let width = shape[spatialDims[1]]
        let strideY = strides[spatialDims[0]]
        let strideX = strides[spatialDims[1]]

        switch multiArray.dataType {
        case .float32:
            let pointer = multiArray.dataPointer.assumingMemoryBound(to: Float32.self)
            return buildSegmentationOutput(width: width, height: height) { x, y in
                pointer[y * strideY + x * strideX]
            }
        case .float16:
            let pointer = multiArray.dataPointer.assumingMemoryBound(to: UInt16.self)
            return buildSegmentationOutput(width: width, height: height) { x, y in
                WoundDetectionGeometry.float16BitsToFloat(pointer[y * strideY + x * strideX])
            }
        case .double:
            let pointer = multiArray.dataPointer.assumingMemoryBound(to: Double.self)
            return buildSegmentationOutput(width: width, height: height) { x, y in
                Float(pointer[y * strideY + x * strideX])
            }
        default:
            return buildSegmentationOutput(width: width, height: height) { x, y in
                var index = [NSNumber](repeating: 0, count: shape.count)
                index[spatialDims[0]] = NSNumber(value: y)
                index[spatialDims[1]] = NSNumber(value: x)
                return multiArray[index].floatValue
            }
        }
    }

    private func extractSegmentationOutput(from pixelBuffer: CVPixelBuffer) throws -> ModelSegmentationOutput {
        CVPixelBufferLockBaseAddress(pixelBuffer, .readOnly)
        defer { CVPixelBufferUnlockBaseAddress(pixelBuffer, .readOnly) }

        let width = CVPixelBufferGetWidth(pixelBuffer)
        let height = CVPixelBufferGetHeight(pixelBuffer)
        let bytesPerRow = CVPixelBufferGetBytesPerRow(pixelBuffer)

        guard let baseAddress = CVPixelBufferGetBaseAddress(pixelBuffer) else {
            throw WoundDetectionError.detectionFailed
        }

        switch CVPixelBufferGetPixelFormatType(pixelBuffer) {
        case kCVPixelFormatType_OneComponent32Float:
            return buildSegmentationOutput(width: width, height: height) { x, y in
                baseAddress.load(fromByteOffset: y * bytesPerRow + x * MemoryLayout<Float32>.size, as: Float32.self)
            }
        case kCVPixelFormatType_OneComponent8:
            return buildSegmentationOutput(width: width, height: height) { x, y in
                Float(baseAddress.load(fromByteOffset: y * bytesPerRow + x, as: UInt8.self)) / 255.0
            }
        default:
            print("❌ Unsupported segmentation pixel format: \(CVPixelBufferGetPixelFormatType(pixelBuffer))")
            throw WoundDetectionError.detectionFailed
        }
    }
}

// MARK: - Pure Detection Geometry (unit-testable)

/// Stateless helpers for the two-stage pipeline: detector tensor decoding, NMS, crop placement
/// and truncation checks. Kept free of Vision/CoreML model state so they can be unit tested.
enum WoundDetectionGeometry {

    struct DetectorProposal: Equatable {
        /// Normalized top-left [0, 1] coordinates
        let normalizedRect: CGRect
        let confidence: Float
    }

    /// Smallest normalized box side accepted from Stage 1 (filters degenerate slivers)
    static let minimumNormalizedBoxSide: CGFloat = 0.01

    /// Smallest crop side in pixels handed to Stage 2
    static let minimumCropSide: CGFloat = 48

    /// Decodes a `[1, N, 5]` or `[N, 5]` detector tensor of `[cx, cy, w, h, score]` rows into
    /// clamped, normalized proposals at or above `confidenceThreshold`.
    static func parseDetectorOutput(_ array: MLMultiArray, confidenceThreshold: Float) throws -> [DetectorProposal] {
        let shape = array.shape.map { $0.intValue }
        let strides = array.strides.map { $0.intValue }

        let rowDimIdx: Int
        let featDimIdx: Int
        if shape.count == 3 && shape[0] == 1 && shape[2] == 5 {
            rowDimIdx = 1
            featDimIdx = 2
        } else if shape.count == 2 && shape[1] == 5 {
            rowDimIdx = 0
            featDimIdx = 1
        } else {
            print("❌ Unexpected detector output shape: \(shape)")
            throw WoundDetectionError.detectionFailed
        }

        let count = shape[rowDimIdx]
        let rowStride = strides[rowDimIdx]
        let featStride = strides[featDimIdx]

        let readValue: (Int, Int) -> Float
        switch array.dataType {
        case .float32:
            let ptr = array.dataPointer.assumingMemoryBound(to: Float32.self)
            readValue = { row, col in ptr[row * rowStride + col * featStride] }
        case .float16:
            let ptr = array.dataPointer.assumingMemoryBound(to: UInt16.self)
            readValue = { row, col in float16BitsToFloat(ptr[row * rowStride + col * featStride]) }
        case .double:
            let ptr = array.dataPointer.assumingMemoryBound(to: Double.self)
            readValue = { row, col in Float(ptr[row * rowStride + col * featStride]) }
        default:
            readValue = { row, col in
                var idx = [NSNumber](repeating: 0, count: shape.count)
                idx[rowDimIdx] = NSNumber(value: row)
                idx[featDimIdx] = NSNumber(value: col)
                return array[idx].floatValue
            }
        }

        var proposals: [DetectorProposal] = []
        for row in 0..<count {
            let score = readValue(row, 4)
            guard score >= confidenceThreshold else { continue }

            let cx = CGFloat(readValue(row, 0))
            let cy = CGFloat(readValue(row, 1))
            let w = CGFloat(readValue(row, 2))
            let h = CGFloat(readValue(row, 3))

            let x1 = max(0.0, min(1.0, cx - 0.5 * w))
            let y1 = max(0.0, min(1.0, cy - 0.5 * h))
            let x2 = max(0.0, min(1.0, cx + 0.5 * w))
            let y2 = max(0.0, min(1.0, cy + 0.5 * h))

            let rect = CGRect(x: x1, y: y1, width: x2 - x1, height: y2 - y1)
            guard rect.width >= minimumNormalizedBoxSide, rect.height >= minimumNormalizedBoxSide else { continue }
            proposals.append(DetectorProposal(normalizedRect: rect, confidence: score))
        }
        return proposals
    }

    /// IEEE 754 half -> single conversion. Hand-rolled because `Float16` is unavailable when
    /// building for x86_64 simulators.
    static func float16BitsToFloat(_ bits: UInt16) -> Float {
        let sign = UInt32(bits & 0x8000) << 16
        let exp = UInt32(bits & 0x7C00) >> 10
        let mant = UInt32(bits & 0x03FF)

        let floatBits: UInt32
        if exp == 0 {
            if mant == 0 {
                floatBits = sign
            } else {
                // Subnormal: renormalize the mantissa
                var m = mant
                var e: UInt32 = 127 - 15 + 1
                while (m & 0x0400) == 0 {
                    m <<= 1
                    e -= 1
                }
                m &= 0x03FF
                floatBits = sign | (e << 23) | (m << 13)
            }
        } else if exp == 0x1F {
            floatBits = sign | 0x7F800000 | (mant << 13)
        } else {
            floatBits = sign | ((exp + (127 - 15)) << 23) | (mant << 13)
        }
        return Float(bitPattern: floatBits)
    }

    /// Greedy NMS, highest score first.
    static func nonMaximumSuppression(_ proposals: [DetectorProposal], iouThreshold: Float) -> [DetectorProposal] {
        let sorted = proposals.sorted { $0.confidence > $1.confidence }
        var kept: [DetectorProposal] = []
        for candidate in sorted {
            let suppressed = kept.contains { existing in
                rectIoU(existing.normalizedRect, candidate.normalizedRect) > CGFloat(iouThreshold)
            }
            if !suppressed {
                kept.append(candidate)
            }
        }
        return kept
    }

    static func rectIoU(_ a: CGRect, _ b: CGRect) -> CGFloat {
        let intersection = a.intersection(b)
        guard !intersection.isNull, !intersection.isEmpty else { return 0.0 }
        let interArea = intersection.width * intersection.height
        let unionArea = a.width * a.height + b.width * b.height - interArea
        guard unionArea > 0 else { return 0.0 }
        return interArea / unionArea
    }

    /// Drops boundaries whose bounding boxes overlap a more confident one above `iouThreshold`.
    static func deduplicate(_ boundaries: [WoundBoundary], iouThreshold: CGFloat) -> [WoundBoundary] {
        let sorted = boundaries.sorted { $0.confidence > $1.confidence }
        var kept: [WoundBoundary] = []
        for candidate in sorted {
            let overlaps = kept.contains { existing in
                rectIoU(existing.boundingBox, candidate.boundingBox) > iouThreshold
            }
            if !overlaps {
                kept.append(candidate)
            }
        }
        return kept
    }

    /// Square, pixel-aligned crop of side `margin × max(w, h)` centred on `box` (all in pixels),
    /// shifted (not shrunk) to stay inside the image and capped at the image's shorter side.
    static func squareCropRect(around box: CGRect, margin: CGFloat, imageWidth: CGFloat, imageHeight: CGFloat) -> CGRect {
        let rawSide = (max(box.width, box.height) * margin).rounded(.up)
        let side = min(min(imageWidth, imageHeight), max(minimumCropSide, rawSide))
        let originX = min(max(0.0, box.midX - side / 2.0), imageWidth - side).rounded(.down)
        let originY = min(max(0.0, box.midY - side / 2.0), imageHeight - side).rounded(.down)
        return CGRect(x: originX, y: originY, width: side, height: side)
    }

    /// True when mask pixels reach a crop edge that lies inside the image, meaning the wound
    /// continues beyond the crop. Crop edges that coincide with the image border don't count.
    static func touchesInteriorCropEdge(
        pixels: [CGPoint],
        maskWidth: Int,
        maskHeight: Int,
        cropRect: CGRect,
        imageWidth: CGFloat,
        imageHeight: CGFloat,
        margin: Int = 1
    ) -> Bool {
        guard !pixels.isEmpty else { return false }
        let leftInterior = cropRect.minX > 0
        let topInterior = cropRect.minY > 0
        let rightInterior = cropRect.maxX < imageWidth
        let bottomInterior = cropRect.maxY < imageHeight

        let lo = CGFloat(margin)
        let hiX = CGFloat(maskWidth - 1 - margin)
        let hiY = CGFloat(maskHeight - 1 - margin)
        return pixels.contains { p in
            (leftInterior && p.x < lo) ||
            (topInterior && p.y < lo) ||
            (rightInterior && p.x > hiX) ||
            (bottomInterior && p.y > hiY)
        }
    }
}
