// Captures one on-screen window and writes framed messages to stdout.
//
//   wincast --list
//   wincast --window ID --width W --height H --fps 30 --bitrate BITS
//
// --list prints a JSON array of {id, app, title, width, height}. width and
// height are pixels.
//
// Each capture message is:
//   u8  type   (1 = video, 2 = audio)
//   u8  flags  (video bit 0 = keyframe)
//   u32 length (big endian)
//   u64 unix nanoseconds (big endian)
//   payload
// Video payload is one Annex-B H.264 access unit (SPS/PPS in front of every
// keyframe). Audio payload is interleaved float32 stereo at 48 kHz.
// Logs go to stderr. The Mac's own speakers are left playing.

import AVFoundation
import CoreMedia
import Foundation
import ScreenCaptureKit
import VideoToolbox

private let typeVideo: UInt8 = 1
private let typeAudio: UInt8 = 2
private let flagKeyframe: UInt8 = 1

private let writeLock = NSLock()

private func fail(_ msg: String) -> Never {
    let line = "wincast: \(msg)\n"
    try? FileHandle.standardError.write(contentsOf: Data(line.utf8))
    exit(1)
}

private func log(_ msg: String) {
    let line = "wincast: \(msg)\n"
    try? FileHandle.standardError.write(contentsOf: Data(line.utf8))
}

private func writeAll(_ data: Data) {
    data.withUnsafeBytes { raw in
        guard let base = raw.baseAddress else { return }
        var off = 0
        while off < raw.count {
            let n = write(STDOUT_FILENO, base + off, raw.count - off)
            if n <= 0 { exit(0) }
            off += n
        }
    }
}

private func emit(type: UInt8, flags: UInt8, unixNs: UInt64, payload: Data) {
    var message = Data(capacity: 14 + payload.count)
    message.append(type)
    message.append(flags)
    var length = UInt32(payload.count).bigEndian
    withUnsafeBytes(of: &length) { message.append(contentsOf: $0) }
    var ts = unixNs.bigEndian
    withUnsafeBytes(of: &ts) { message.append(contentsOf: $0) }
    message.append(payload)
    writeLock.lock()
    writeAll(message)
    writeLock.unlock()
}

private func unixNanoseconds(_ time: CMTime) -> UInt64 {
    let host = CMClockGetHostTimeClock()
    let nowHost = CMTimeGetSeconds(CMClockGetTime(host))
    let sample = CMTimeGetSeconds(time)
    let unix = Date().timeIntervalSince1970 - (nowHost - sample)
    return UInt64(max(0, unix) * 1_000_000_000)
}

private func option(_ name: String) -> String? {
    let args = CommandLine.arguments
    guard let index = args.firstIndex(of: name), index + 1 < args.count else { return nil }
    return args[index + 1]
}

private func optionInt(_ name: String) -> Int? {
    guard let text = option(name) else { return nil }
    return Int(text)
}

private struct ListedWindow: Codable {
    let id: UInt32
    let app: String
    let title: String
    let width: Int
    let height: Int
}

private func pixelSize(of window: SCWindow, displays: [SCDisplay]) -> (Int, Int) {
    let frame = window.frame
    let display = displays.max { lhs, rhs in
        lhs.frame.intersection(frame).area < rhs.frame.intersection(frame).area
    }
    let scale: CGFloat
    if let display, display.frame.width > 0 {
        scale = CGFloat(display.width) / display.frame.width
    } else {
        scale = NSScreen.main?.backingScaleFactor ?? 2
    }
    return (max(1, Int((frame.width * scale).rounded())), max(1, Int((frame.height * scale).rounded())))
}

private extension CGRect {
    var area: CGFloat { isNull || isInfinite ? 0 : max(0, width) * max(0, height) }
}

/// Capture one window without SCContentFilter(desktopIndependentWindow:), which
/// aborts in SkyLight on macOS 27.
private func contentFilter(for window: SCWindow, content: SCShareableContent) -> SCContentFilter {
    let frame = window.frame
    let display = content.displays.max { lhs, rhs in
        lhs.frame.intersection(frame).area < rhs.frame.intersection(frame).area
    }
    if let display {
        return SCContentFilter(display: display, including: [window])
    }
    return SCContentFilter(desktopIndependentWindow: window)
}

@MainActor
private func shareableContent() async throws -> SCShareableContent {
    do {
        return try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
    } catch {
        fail(
            "Screen Recording permission is required. Allow CastMyMac in System Settings > Privacy & Security > Screen & System Audio Recording, then try again. (\(error.localizedDescription))"
        )
    }
}

@MainActor
private func listWindows() async throws {
    let content = try await shareableContent()
    var listed: [ListedWindow] = []
    for window in content.windows {
        let title = (window.title ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let app = window.owningApplication?.applicationName ?? ""
        let bundle = window.owningApplication?.bundleIdentifier ?? ""
        if title.isEmpty || bundle == "com.aung.castbar" { continue }
        let (width, height) = pixelSize(of: window, displays: content.displays)
        if window.frame.width < 80 || window.frame.height < 80 { continue }
        listed.append(ListedWindow(id: window.windowID, app: app.isEmpty ? "Window" : app, title: title, width: width, height: height))
    }
    listed.sort { lhs, rhs in
        if lhs.app != rhs.app { return lhs.app.localizedCaseInsensitiveCompare(rhs.app) == .orderedAscending }
        return lhs.title.localizedCaseInsensitiveCompare(rhs.title) == .orderedAscending
    }
    let data = try JSONEncoder().encode(listed)
    writeAll(data)
    writeAll(Data("\n".utf8))
}

private final class Capture: NSObject, SCStreamOutput, SCStreamDelegate, @unchecked Sendable {
    let width: Int32
    let height: Int32
    let fps: Int32
    let bitrate: Int
    var stream: SCStream?
    private var windowID: UInt32 = 0
    private var captureAudio = true
    private var restarts = 0
    private var lastRestart = Date.distantPast
    private var opening = false
    private var session: VTCompressionSession?
    private var converter: AVAudioConverter?
    private var converterFormat: AVAudioFormat?
    private let encodeLock = NSLock()
    private var encoding = false
    private var submitted = 0
    private var sawAudio = false
    private var announcedSilence = false

    init(width: Int, height: Int, fps: Int, bitrate: Int) {
        self.width = Int32(width)
        self.height = Int32(height)
        self.fps = Int32(fps)
        self.bitrate = bitrate
    }

    @MainActor
    func start(windowID: UInt32) async throws {
        self.windowID = windowID
        var session: VTCompressionSession?
        let status = VTCompressionSessionCreate(
            allocator: kCFAllocatorDefault,
            width: width,
            height: height,
            codecType: kCMVideoCodecType_H264,
            encoderSpecification: nil,
            imageBufferAttributes: nil,
            compressedDataAllocator: nil,
            outputCallback: { refcon, _, status, _, sampleBuffer in
                guard let refcon else { return }
                let capture = Unmanaged<Capture>.fromOpaque(refcon).takeUnretainedValue()
                capture.encodeLock.lock()
                capture.encoding = false
                capture.encodeLock.unlock()
                guard status == noErr, let sampleBuffer else {
                    if status != noErr { log("encode failed (\(status))") }
                    return
                }
                capture.emitVideo(sampleBuffer)
            },
            refcon: Unmanaged.passUnretained(self).toOpaque(),
            compressionSessionOut: &session
        )
        if status != noErr || session == nil { fail("could not create the H.264 encoder", status) }
        self.session = session
        setProperty(kVTCompressionPropertyKey_RealTime, kCFBooleanTrue)
        setProperty(kVTCompressionPropertyKey_AllowFrameReordering, kCFBooleanFalse)
        setProperty(kVTCompressionPropertyKey_ProfileLevel, kVTProfileLevel_H264_Baseline_AutoLevel)
        setProperty(kVTCompressionPropertyKey_H264EntropyMode, kVTH264EntropyMode_CAVLC)
        setProperty(kVTCompressionPropertyKey_AverageBitRate, NSNumber(value: bitrate))
        setProperty(kVTCompressionPropertyKey_ExpectedFrameRate, NSNumber(value: fps))
        setProperty(kVTCompressionPropertyKey_MaxKeyFrameInterval, NSNumber(value: fps * 2))
        setProperty(kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration, NSNumber(value: 2))
        VTCompressionSessionPrepareToEncodeFrames(session!)
        try await openStream()
        log("capturing \(width)x\(height) @ \(fps) fps, \(bitrate) bps")
        DispatchQueue.global().asyncAfter(deadline: .now() + 2) { [weak self] in
            guard let self, !self.sawAudio, !self.announcedSilence else { return }
            self.announcedSilence = true
            log("no app audio yet; the picture will keep going")
        }
    }

    /// desktopIndependentWindow aborts inside SkyLight on macOS 27. Including
    /// the window on its display captures the same pixels without that path.
    @MainActor
    private func openStream() async throws {
        opening = true
        defer { opening = false }
        let content = try await shareableContent()
        guard let window = content.windows.first(where: { $0.windowID == windowID }) else {
            fail("That window is no longer open")
        }
        let filter = contentFilter(for: window, content: content)
        let config = SCStreamConfiguration()
        config.width = Int(width)
        config.height = Int(height)
        config.minimumFrameInterval = CMTime(value: 1, timescale: fps)
        config.queueDepth = 3
        config.pixelFormat = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        config.showsCursor = true
        config.capturesAudio = captureAudio
        if captureAudio {
            config.sampleRate = 48000
            config.channelCount = 2
            config.excludesCurrentProcessAudio = true
        }
        if #available(macOS 14.0, *) {
            config.scalesToFit = true
        }

        let stream = SCStream(filter: filter, configuration: config, delegate: self)
        try stream.addStreamOutput(self, type: .screen, sampleHandlerQueue: DispatchQueue(label: "wincast.video"))
        if captureAudio {
            try stream.addStreamOutput(self, type: .audio, sampleHandlerQueue: DispatchQueue(label: "wincast.audio"))
        }
        try await stream.startCapture()
        self.stream = stream
        requestKeyframe()
    }

    private func requestKeyframe() {
        encodeLock.lock()
        submitted = 0
        encodeLock.unlock()
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        // A replaced stream still reports the stop that made us replace it.
        if stream !== self.stream || opening { return }
        let ns = error as NSError
        let interrupted = ns.domain == SCStreamErrorDomain && [
            SCStreamError.failedApplicationConnectionInterrupted.rawValue,
            SCStreamError.failedApplicationConnectionInvalid.rawValue,
            SCStreamError.systemStoppedStream.rawValue,
        ].contains(ns.code)
        guard interrupted else {
            log("window capture stopped: \(error.localizedDescription)")
            exit(1)
        }
        Task { @MainActor in
            await self.recover(from: error)
        }
    }

    /// ScreenCaptureKit drops the capture when its connection to the system
    /// recorder blips. Start it again. If that happens again immediately while
    /// audio is on, keep the picture and drop the audio tap.
    @MainActor
    private func recover(from error: Error) async {
        if opening { return }
        let recent = Date().timeIntervalSince(lastRestart) < 4
        if recent && captureAudio {
            captureAudio = false
            log("app audio interrupted the capture; the picture will keep going")
        } else if restarts >= 4 {
            log("window capture stopped: \(error.localizedDescription)")
            exit(1)
        }
        restarts += 1
        lastRestart = Date()
        log("capture connection interrupted; starting it again")
        try? await Task.sleep(nanoseconds: 400_000_000)
        do {
            try await openStream()
            log("capture restarted")
        } catch {
            log("window capture stopped: \(error.localizedDescription)")
            exit(1)
        }
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard CMSampleBufferDataIsReady(sampleBuffer) else { return }
        if type == .audio {
            emitAudio(sampleBuffer)
            return
        }
        guard type == .screen, let image = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        encodeLock.lock()
        let busy = encoding
        if !busy { encoding = true }
        encodeLock.unlock()
        if busy { return }
        let pts = CMSampleBufferGetPresentationTimeStamp(sampleBuffer)
        let duration = CMTime(value: 1, timescale: fps)
        let force = submitted == 0
        submitted += 1
        let properties = force ? [kVTEncodeFrameOptionKey_ForceKeyFrame: true] as CFDictionary : nil
        var flags: VTEncodeInfoFlags = []
        let status = VTCompressionSessionEncodeFrame(
            session!,
            imageBuffer: image,
            presentationTimeStamp: pts,
            duration: duration,
            frameProperties: properties,
            sourceFrameRefcon: nil,
            infoFlagsOut: &flags
        )
        if status != noErr {
            encodeLock.lock()
            encoding = false
            encodeLock.unlock()
            log("encode submit failed (\(status))")
        }
    }

    private func setProperty(_ key: CFString, _ value: CFTypeRef) {
        guard let session else { return }
        let status = VTSessionSetProperty(session, key: key, value: value)
        if status != noErr { log("encoder ignored \(key) (\(status))") }
    }

    private func emitVideo(_ sampleBuffer: CMSampleBuffer) {
        guard let payload = annexB(sampleBuffer) else { return }
        let key = isKeyframe(sampleBuffer)
        emit(
            type: typeVideo,
            flags: key ? flagKeyframe : 0,
            unixNs: unixNanoseconds(CMSampleBufferGetPresentationTimeStamp(sampleBuffer)),
            payload: payload
        )
    }

    private func emitAudio(_ sampleBuffer: CMSampleBuffer) {
        guard let pcm = convertAudio(sampleBuffer), !pcm.isEmpty else { return }
        if !sawAudio {
            sawAudio = true
            log("receiving app audio")
        }
        emit(
            type: typeAudio,
            flags: 0,
            unixNs: unixNanoseconds(CMSampleBufferGetPresentationTimeStamp(sampleBuffer)),
            payload: pcm
        )
        return
    }

    private func convertAudio(_ sampleBuffer: CMSampleBuffer) -> Data? {
        guard let description = CMSampleBufferGetFormatDescription(sampleBuffer),
            let asbd = CMAudioFormatDescriptionGetStreamBasicDescription(description),
            let sourceFormat = AVAudioFormat(streamDescription: asbd)
        else { return nil }
        let frames = AVAudioFrameCount(CMSampleBufferGetNumSamples(sampleBuffer))
        guard frames > 0, let source = AVAudioPCMBuffer(pcmFormat: sourceFormat, frameCapacity: frames) else { return nil }
        source.frameLength = frames
        let copied = CMSampleBufferCopyPCMDataIntoAudioBufferList(
            sampleBuffer, at: 0, frameCount: Int32(frames), into: source.mutableAudioBufferList)
        guard copied == noErr else { return nil }

        if sourceFormat.commonFormat == .pcmFormatFloat32 && sourceFormat.sampleRate == 48000
            && sourceFormat.channelCount == 2 && sourceFormat.isInterleaved
        {
            let audio = source.audioBufferList.pointee.mBuffers
            guard let data = audio.mData else { return nil }
            return Data(bytes: data, count: Int(source.frameLength) * 8)
        }

        guard let destinationFormat = AVAudioFormat(
            commonFormat: .pcmFormatFloat32, sampleRate: 48000, channels: 2, interleaved: true
        ) else { return nil }
        if converter == nil || converterFormat?.sampleRate != sourceFormat.sampleRate
            || converterFormat?.channelCount != sourceFormat.channelCount
            || converterFormat?.isInterleaved != sourceFormat.isInterleaved
        {
            converter = AVAudioConverter(from: sourceFormat, to: destinationFormat)
            converterFormat = sourceFormat
        }
        guard let converter else { return nil }
        let capacity = AVAudioFrameCount(Double(frames) * 48000 / sourceFormat.sampleRate) + 32
        guard let destination = AVAudioPCMBuffer(pcmFormat: destinationFormat, frameCapacity: capacity) else { return nil }
        var given = false
        var error: NSError?
        converter.convert(to: destination, error: &error) { _, status in
            if given {
                status.pointee = .noDataNow
                return nil
            }
            given = true
            status.pointee = .haveData
            return source
        }
        guard error == nil, destination.frameLength > 0 else { return nil }
        let audio = destination.audioBufferList.pointee.mBuffers
        guard let data = audio.mData else { return nil }
        return Data(bytes: data, count: Int(destination.frameLength) * 8)
    }
}

private func isKeyframe(_ sampleBuffer: CMSampleBuffer) -> Bool {
    guard let attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, createIfNecessary: false) as? [[CFString: Any]],
        let first = attachments.first
    else { return true }
    return (first[kCMSampleAttachmentKey_NotSync] as? Bool) != true
}

private func annexB(_ sampleBuffer: CMSampleBuffer) -> Data? {
    guard let block = CMSampleBufferGetDataBuffer(sampleBuffer) else { return nil }
    var length = 0
    var pointer: UnsafeMutablePointer<Int8>?
    guard CMBlockBufferGetDataPointer(block, atOffset: 0, lengthAtOffsetOut: nil, totalLengthOut: &length, dataPointerOut: &pointer) == noErr,
        let pointer, length > 0
    else { return nil }

    var out = Data()
    var nalLength = 4
    if isKeyframe(sampleBuffer), let format = CMSampleBufferGetFormatDescription(sampleBuffer) {
        var count = 0
        var headerLength = Int32(4)
        if CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
            format, parameterSetIndex: 0, parameterSetPointerOut: nil, parameterSetSizeOut: nil,
            parameterSetCountOut: &count, nalUnitHeaderLengthOut: &headerLength
        ) == noErr {
            nalLength = Int(headerLength)
            for index in 0..<count {
                var setPointer: UnsafePointer<UInt8>?
                var setSize = 0
                guard CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                    format, parameterSetIndex: index, parameterSetPointerOut: &setPointer, parameterSetSizeOut: &setSize,
                    parameterSetCountOut: nil, nalUnitHeaderLengthOut: nil
                ) == noErr, let setPointer else { continue }
                out.append(contentsOf: [0, 0, 0, 1])
                out.append(setPointer, count: setSize)
            }
        }
    }

    let bytes = UnsafeRawBufferPointer(start: pointer, count: length)
    var offset = 0
    while offset + nalLength <= bytes.count {
        var nalSize = 0
        for byte in bytes[offset..<(offset + nalLength)] {
            nalSize = (nalSize << 8) | Int(byte)
        }
        offset += nalLength
        guard nalSize > 0, offset + nalSize <= bytes.count else { break }
        out.append(contentsOf: [0, 0, 0, 1])
        out.append(contentsOf: bytes[offset..<(offset + nalSize)])
        offset += nalSize
    }
    return out.isEmpty ? nil : out
}

private func fail(_ msg: String, _ status: OSStatus) -> Never {
    fail("\(msg) (\(status))")
}

signal(SIGPIPE, SIG_IGN)

if CommandLine.arguments.contains("--list") {
    Task { @MainActor in
        do { try await listWindows() } catch { fail(error.localizedDescription) }
        exit(0)
    }
    dispatchMain()
}

guard let windowID = optionInt("--window").flatMap({ UInt32(exactly: $0) }) else {
    fail("usage: wincast --list | wincast --window ID --width W --height H [--fps 30] [--bitrate BITS]")
}
let width = optionInt("--width") ?? 1280
let height = optionInt("--height") ?? 720
let fps = optionInt("--fps") ?? 30
let bitrate = optionInt("--bitrate") ?? 4_000_000
guard width >= 2, height >= 2, fps > 0, bitrate > 0 else { fail("width, height, fps, and bitrate must be positive") }

private let capture = Capture(width: width, height: height, fps: fps, bitrate: bitrate)
Task { @MainActor in
    do { try await capture.start(windowID: windowID) }
    catch { fail(error.localizedDescription) }
}
dispatchMain()
