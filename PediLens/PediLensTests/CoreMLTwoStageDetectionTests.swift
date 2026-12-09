//
//  CoreMLTwoStageDetectionTests.swift
//  PediLensTests
//
//  Tests for the two-stage CoreML wound detection pipeline: detector tensor decoding, NMS,
//  Stage-2 crop placement and truncation checks, plus end-to-end service invariants.
//

import XCTest
import CoreML
import UIKit
@testable import PediLens

// MARK: - Detector Output Decoding

final class DetectorOutputDecodingTests: XCTestCase {

    /// Builds a `[1, N, 5]` tensor of `[cx, cy, w, h, score]` rows.
    private func makeDetections(_ rows: [[Float]], dataType: MLMultiArrayDataType = .float32) throws -> MLMultiArray {
        let array = try MLMultiArray(shape: [1, NSNumber(value: rows.count), 5], dataType: dataType)
        for (r, row) in rows.enumerated() {
            for (c, value) in row.enumerated() {
                array[[0, NSNumber(value: r), NSNumber(value: c)]] = NSNumber(value: value)
            }
        }
        return array
    }

    func testDecodesCenterSizeIntoTopLeftNormalizedRect() throws {
        let array = try makeDetections([[0.5, 0.4, 0.2, 0.1, 0.9]])
        let proposals = try WoundDetectionGeometry.parseDetectorOutput(array, confidenceThreshold: 0.35)

        XCTAssertEqual(proposals.count, 1)
        let rect = try XCTUnwrap(proposals.first).normalizedRect
        XCTAssertEqual(rect.minX, 0.4, accuracy: 1e-5)
        XCTAssertEqual(rect.minY, 0.35, accuracy: 1e-5)
        XCTAssertEqual(rect.width, 0.2, accuracy: 1e-5)
        XCTAssertEqual(rect.height, 0.1, accuracy: 1e-5)
    }

    func testDropsLowScoresAndDegenerateBoxes() throws {
        let array = try makeDetections([
            [0.5, 0.5, 0.2, 0.2, 0.34],     // below threshold
            [0.5, 0.5, 0.005, 0.2, 0.90],   // sliver narrower than 1% of the frame
            [0.3, 0.3, 0.1, 0.1, 0.35]      // exactly at threshold: kept
        ])
        let proposals = try WoundDetectionGeometry.parseDetectorOutput(array, confidenceThreshold: 0.35)

        XCTAssertEqual(proposals.count, 1)
        XCTAssertEqual(proposals.first?.confidence, 0.35)
    }

    func testClampsBoxesThatSpillOutsideTheFrame() throws {
        let array = try makeDetections([[0.95, 0.05, 0.3, 0.3, 0.8]])
        let proposals = try WoundDetectionGeometry.parseDetectorOutput(array, confidenceThreshold: 0.35)
        let rect = try XCTUnwrap(proposals.first).normalizedRect

        XCTAssertEqual(rect.minY, 0)
        XCTAssertEqual(rect.maxX, 1.0, accuracy: 1e-5)
        XCTAssertEqual(rect.width, 0.2, accuracy: 1e-5)
    }

    func testReadsFloat16AndTwoDimensionalOutputs() throws {
        let array = try MLMultiArray(shape: [2, 5], dataType: .float16)
        let rows: [[Float]] = [[0.5, 0.5, 0.25, 0.25, 0.75], [0.2, 0.2, 0.1, 0.1, 0.1]]
        for (r, row) in rows.enumerated() {
            for (c, value) in row.enumerated() {
                array[[NSNumber(value: r), NSNumber(value: c)]] = NSNumber(value: value)
            }
        }

        let proposals = try WoundDetectionGeometry.parseDetectorOutput(array, confidenceThreshold: 0.35)
        XCTAssertEqual(proposals.count, 1)
        XCTAssertEqual(proposals.first?.confidence, 0.75)
        XCTAssertEqual(try XCTUnwrap(proposals.first).normalizedRect.minX, 0.375, accuracy: 1e-3)
    }

    func testRejectsUnexpectedShapes() throws {
        let array = try MLMultiArray(shape: [1, 10, 6], dataType: .float32)
        XCTAssertThrowsError(try WoundDetectionGeometry.parseDetectorOutput(array, confidenceThreshold: 0.35))
    }

    func testConvertsHalfPrecisionBits() {
        let cases: [(UInt16, Float)] = [
            (0x0000, 0),
            (0x3C00, 1),
            (0xC000, -2),
            (0x3800, 0.5),
            (0x7BFF, 65504),
            (0x0001, 5.9604645e-8),   // smallest subnormal
            (0x7C00, .infinity)
        ]
        for (bits, expected) in cases {
            XCTAssertEqual(WoundDetectionGeometry.float16BitsToFloat(bits), expected, "bits 0x\(String(bits, radix: 16))")
        }
        XCTAssertTrue(WoundDetectionGeometry.float16BitsToFloat(0x7E00).isNaN)
    }
}

// MARK: - Suppression & Deduplication

final class SuppressionTests: XCTestCase {

    private func proposal(_ x: CGFloat, _ y: CGFloat, _ w: CGFloat, _ h: CGFloat, _ score: Float) -> WoundDetectionGeometry.DetectorProposal {
        .init(normalizedRect: CGRect(x: x, y: y, width: w, height: h), confidence: score)
    }

    func testRectIoUMatchesHandComputedValues() {
        let a = CGRect(x: 0, y: 0, width: 2, height: 2)
        XCTAssertEqual(WoundDetectionGeometry.rectIoU(a, a), 1)
        XCTAssertEqual(WoundDetectionGeometry.rectIoU(a, CGRect(x: 1, y: 0, width: 2, height: 2)), 2.0 / 6.0, accuracy: 1e-9)
        XCTAssertEqual(WoundDetectionGeometry.rectIoU(a, CGRect(x: 5, y: 5, width: 1, height: 1)), 0)
        XCTAssertEqual(WoundDetectionGeometry.rectIoU(a, CGRect(x: 2, y: 0, width: 1, height: 1)), 0)
    }

    func testKeepsHighestScoringOfOverlappingBoxesAndDistinctWounds() {
        let kept = WoundDetectionGeometry.nonMaximumSuppression([
            proposal(0.10, 0.10, 0.20, 0.20, 0.60),
            proposal(0.11, 0.11, 0.20, 0.20, 0.90),   // overlaps the first, higher score
            proposal(0.60, 0.60, 0.20, 0.20, 0.50)    // separate wound
        ], iouThreshold: 0.45)

        XCTAssertEqual(kept.map(\.confidence), [0.90, 0.50])
    }

    func testDeduplicatesOverlappingBoundariesByConfidence() {
        func boundary(_ rect: CGRect, _ confidence: Float) -> WoundBoundary {
            WoundBoundary(
                points: [rect.origin, CGPoint(x: rect.maxX, y: rect.minY), CGPoint(x: rect.maxX, y: rect.maxY)],
                confidence: confidence,
                boundingBox: rect,
                detectionMethod: .automatic(modelVersion: "test")
            )
        }
        let kept = WoundDetectionGeometry.deduplicate([
            boundary(CGRect(x: 0, y: 0, width: 100, height: 100), 0.7),
            boundary(CGRect(x: 5, y: 5, width: 100, height: 100), 0.8),
            boundary(CGRect(x: 300, y: 300, width: 50, height: 50), 0.6)
        ], iouThreshold: 0.65)

        XCTAssertEqual(kept.map(\.confidence), [0.8, 0.6])
    }
}

// MARK: - Stage-2 Crop Placement

final class CropPlacementTests: XCTestCase {

    func testCentersSquareCropOnTheBox() {
        let crop = WoundDetectionGeometry.squareCropRect(
            around: CGRect(x: 400, y: 300, width: 100, height: 50),
            margin: 2.8, imageWidth: 3000, imageHeight: 4000
        )
        XCTAssertEqual(crop.width, 280)
        XCTAssertEqual(crop.height, 280)
        XCTAssertEqual(crop.midX, 450)
        XCTAssertEqual(crop.midY, 325)
    }

    func testShiftsCropInsideTheImageInsteadOfShrinkingIt() {
        let crop = WoundDetectionGeometry.squareCropRect(
            around: CGRect(x: 0, y: 3950, width: 100, height: 50),
            margin: 2.8, imageWidth: 3000, imageHeight: 4000
        )
        XCTAssertEqual(crop.width, 280)
        XCTAssertEqual(crop.minX, 0)
        XCTAssertEqual(crop.maxY, 4000)
    }

    func testCapsCropAtShorterImageSideAndEnforcesMinimum() {
        let huge = WoundDetectionGeometry.squareCropRect(
            around: CGRect(x: 500, y: 500, width: 2000, height: 2000),
            margin: 2.8, imageWidth: 3000, imageHeight: 4000
        )
        XCTAssertEqual(huge.width, 3000)
        XCTAssertEqual(huge.minX, 0)

        let tiny = WoundDetectionGeometry.squareCropRect(
            around: CGRect(x: 500, y: 500, width: 4, height: 4),
            margin: 2.8, imageWidth: 3000, imageHeight: 4000
        )
        XCTAssertEqual(tiny.width, WoundDetectionGeometry.minimumCropSide)
    }

    func testFlagsMaskReachingAnInteriorCropEdge() {
        let crop = CGRect(x: 100, y: 100, width: 300, height: 300)
        let pixels = [CGPoint(x: 383, y: 200)]  // right edge of a 384-wide mask
        XCTAssertTrue(WoundDetectionGeometry.touchesInteriorCropEdge(
            pixels: pixels, maskWidth: 384, maskHeight: 384,
            cropRect: crop, imageWidth: 1000, imageHeight: 1000
        ))
    }

    func testIgnoresCropEdgesThatAreAlsoTheImageBorder() {
        let crop = CGRect(x: 0, y: 0, width: 300, height: 300)
        let pixels = [CGPoint(x: 0, y: 150), CGPoint(x: 150, y: 0)]
        XCTAssertFalse(WoundDetectionGeometry.touchesInteriorCropEdge(
            pixels: pixels, maskWidth: 384, maskHeight: 384,
            cropRect: crop, imageWidth: 1000, imageHeight: 1000
        ))
    }

    func testIgnoresMaskWellInsideTheCrop() {
        let crop = CGRect(x: 100, y: 100, width: 300, height: 300)
        let pixels = (100..<200).map { CGPoint(x: $0, y: 192) }
        XCTAssertFalse(WoundDetectionGeometry.touchesInteriorCropEdge(
            pixels: pixels, maskWidth: 384, maskHeight: 384,
            cropRect: crop, imageWidth: 1000, imageHeight: 1000
        ))
    }
}

// MARK: - Service Invariants

final class TwoStageServiceInvariantTests: XCTestCase {

    private var service: CoreMLWoundDetectionService!

    override func setUp() {
        super.setUp()
        service = CoreMLWoundDetectionService()
    }

    override func tearDown() {
        service = nil
        super.tearDown()
    }

    func testEmptyImageThrowsInvalidImage() async {
        do {
            _ = try await service.detectWoundBoundary(in: UIImage(), calibration: nil)
            XCTFail("Expected WoundDetectionError.invalidImage")
        } catch WoundDetectionError.invalidImage {
            // Expected
        } catch {
            XCTFail("Expected WoundDetectionError.invalidImage, got \(error)")
        }
    }

    func testDetectedBoundariesStayInsideTheImage() async throws {
        let size = CGSize(width: 640, height: 480)
        let image = UIGraphicsImageRenderer(size: size).image { ctx in
            UIColor(red: 0.90, green: 0.78, blue: 0.68, alpha: 1).setFill()
            ctx.fill(CGRect(origin: .zero, size: size))
            UIColor(red: 0.76, green: 0.18, blue: 0.18, alpha: 1).setFill()
            ctx.cgContext.fillEllipse(in: CGRect(x: 260, y: 190, width: 110, height: 90))
        }

        let boundaries: [WoundBoundary]
        do {
            boundaries = try await service.detectMultipleWoundBoundaries(in: image, calibration: nil)
        } catch WoundDetectionError.noContoursFound {
            // A real-photo detector may reasonably reject a flat vector drawing
            return
        }

        for (index, boundary) in boundaries.enumerated() {
            XCTAssertEqual(boundary.woundNumber, index + 1)
            XCTAssertGreaterThanOrEqual(boundary.points.count, 3)
            XCTAssertTrue((0...1).contains(boundary.confidence))
            for point in boundary.points {
                XCTAssertTrue((0...size.width).contains(point.x))
                XCTAssertTrue((0...size.height).contains(point.y))
            }
        }
    }

    func testManualRefinementMarksBoundaryRefined() {
        let original = WoundBoundary(
            points: [
                CGPoint(x: 100, y: 100),
                CGPoint(x: 200, y: 100),
                CGPoint(x: 200, y: 200),
                CGPoint(x: 100, y: 200)
            ],
            confidence: 0.85,
            boundingBox: CGRect(x: 100, y: 100, width: 100, height: 100),
            detectionMethod: .automatic(modelVersion: "CoreML-2Stage-2.0")
        )

        let refined = service.refineDetection(original, with: [CGPoint(x: 230, y: 150)])
        XCTAssertGreaterThan(refined.points.count, original.points.count)
        guard case .refined(let confidence) = refined.detectionMethod else {
            return XCTFail("Expected refined detection method, got \(refined.detectionMethod)")
        }
        XCTAssertEqual(confidence, 0.85, accuracy: 0.001)
    }
}
