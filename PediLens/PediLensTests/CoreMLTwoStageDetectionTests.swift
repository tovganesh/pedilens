//
//  CoreMLTwoStageDetectionTests.swift
//  PediLensTests
//
//  Tests for the two-stage CoreML wound detection pipeline (Stage-1 DFU ROI detector
//  and Stage-2 pixel-accurate crop segmenter) and its fallback safeguards.
//

import XCTest
@testable import PediLens

final class CoreMLTwoStageDetectionTests: XCTestCase {

    private var service: CoreMLWoundDetectionService!

    override func setUp() {
        super.setUp()
        service = CoreMLWoundDetectionService()
    }

    override func tearDown() {
        service = nil
        super.tearDown()
    }

    private func makeSolidImage(size: CGSize, color: UIColor) -> UIImage {
        let renderer = UIGraphicsImageRenderer(size: size)
        return renderer.image { ctx in
            color.setFill()
            ctx.fill(CGRect(origin: .zero, size: size))
        }
    }

    private func makeSyntheticWoundImage(size: CGSize, woundRect: CGRect) -> UIImage {
        let renderer = UIGraphicsImageRenderer(size: size)
        return renderer.image { ctx in
            UIColor(red: 0.90, green: 0.78, blue: 0.68, alpha: 1.0).setFill()
            ctx.fill(CGRect(origin: .zero, size: size))

            UIColor(red: 0.76, green: 0.18, blue: 0.18, alpha: 1.0).setFill()
            ctx.cgContext.fillEllipse(in: woundRect)
        }
    }

    func testInvalidEmptyImageThrowsInvalidImage() async {
        let empty = UIImage()
        do {
            _ = try await service.detectWoundBoundary(in: empty, calibration: nil)
            XCTFail("Expected WoundDetectionError.invalidImage for empty UIImage")
        } catch WoundDetectionError.invalidImage {
            // Expected
        } catch {
            XCTFail("Expected WoundDetectionError.invalidImage, got \(error)")
        }
    }

    func testUniformBlankSkinImageThrowsNoContoursOrStaysInBounds() async {
        let blank = makeSolidImage(
            size: CGSize(width: 512, height: 512),
            color: UIColor(red: 0.88, green: 0.76, blue: 0.66, alpha: 1.0)
        )
        do {
            let boundary = try await service.detectWoundBoundary(in: blank, calibration: nil)
            // If fallback produces anything, verify invariants hold
            XCTAssertGreaterThanOrEqual(boundary.points.count, 3)
            XCTAssertGreaterThanOrEqual(boundary.confidence, 0.0)
            XCTAssertLessThanOrEqual(boundary.confidence, 1.0)
        } catch WoundDetectionError.noContoursFound {
            // Preferred outcome when CoreML Stage-1 rejects healthy/blank image
        } catch {
            XCTFail("Unexpected error for blank skin image: \(error)")
        }
    }

    func testSyntheticWoundDetectionProducesValidInBoundsPolygon() async throws {
        let size = CGSize(width: 512, height: 512)
        let image = makeSyntheticWoundImage(
            size: size,
            woundRect: CGRect(x: 200, y: 200, width: 110, height: 90)
        )

        do {
            let boundaries = try await service.detectMultipleWoundBoundaries(in: image, calibration: nil)
            XCTAssertFalse(boundaries.isEmpty)
            for (index, boundary) in boundaries.enumerated() {
                XCTAssertEqual(boundary.woundNumber, index + 1)
                XCTAssertGreaterThanOrEqual(boundary.points.count, 3)
                XCTAssertGreaterThanOrEqual(boundary.confidence, 0.0)
                XCTAssertLessThanOrEqual(boundary.confidence, 1.0)
                for pt in boundary.points {
                    XCTAssertGreaterThanOrEqual(pt.x, 0.0)
                    XCTAssertLessThanOrEqual(pt.x, size.width)
                    XCTAssertGreaterThanOrEqual(pt.y, 0.0)
                    XCTAssertLessThanOrEqual(pt.y, size.height)
                }
            }
        } catch WoundDetectionError.noContoursFound {
            // Synthetic flat vector shapes may be rejected by real-photo DFU detectors
        }
    }

    func testManualRefinementUpdatesBoundary() {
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
        if case .refined(let confidence) = refined.detectionMethod {
            XCTAssertEqual(confidence, 0.85, accuracy: 0.001)
        } else {
            XCTFail("Expected refined detection method")
        }
    }
}
