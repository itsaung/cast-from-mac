// Captures all system audio with a Core Audio process tap (macOS 14.2+) and
// writes it to stdout as interleaved float32 stereo at 48 kHz.
// By default the tapped audio is muted on the Mac's own output device.
//
//   systap [--no-mute] [--buffer FRAMES]

import AVFoundation
import CoreAudio
import Foundation

func fail(_ msg: String, _ status: OSStatus = 0) -> Never {
    FileHandle.standardError.write("systap: \(msg) (\(status))\n".data(using: .utf8)!)
    exit(1)
}

func log(_ msg: String) {
    FileHandle.standardError.write("systap: \(msg)\n".data(using: .utf8)!)
}

func getProp<T>(_ obj: AudioObjectID, _ selector: AudioObjectPropertySelector, _ value: inout T) -> OSStatus {
    var addr = AudioObjectPropertyAddress(
        mSelector: selector, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
    var size = UInt32(MemoryLayout<T>.size)
    return AudioObjectGetPropertyData(obj, &addr, 0, nil, &size, &value)
}

let args = CommandLine.arguments
let mute = !args.contains("--no-mute")
var bufferFrames: UInt32 = 256
if let i = args.firstIndex(of: "--buffer"), i + 1 < args.count, let n = UInt32(args[i + 1]) {
    bufferFrames = n
}
signal(SIGPIPE, SIG_IGN)

// 1. Global tap on every process.
let tapDesc = CATapDescription(stereoGlobalTapButExcludeProcesses: [])
tapDesc.uuid = UUID()
tapDesc.isPrivate = true
tapDesc.muteBehavior = mute ? .muted : .unmuted
var tapID = AudioObjectID(kAudioObjectUnknown)
var st = AudioHardwareCreateProcessTap(tapDesc, &tapID)
if st != noErr { fail("AudioHardwareCreateProcessTap failed", st) }

// 2. Private aggregate device clocked by the current output device, carrying the tap.
var outputDevice = AudioObjectID(kAudioObjectUnknown)
st = getProp(AudioObjectID(kAudioObjectSystemObject), kAudioHardwarePropertyDefaultSystemOutputDevice, &outputDevice)
if st != noErr { fail("no default output device", st) }
var outputUID: CFString = "" as CFString
st = getProp(outputDevice, kAudioDevicePropertyDeviceUID, &outputUID)
if st != noErr { fail("cannot read output device UID", st) }

let aggDesc: [String: Any] = [
    kAudioAggregateDeviceNameKey: "castaudio-tap",
    kAudioAggregateDeviceUIDKey: UUID().uuidString,
    kAudioAggregateDeviceMainSubDeviceKey: outputUID as String,
    kAudioAggregateDeviceIsPrivateKey: true,
    kAudioAggregateDeviceIsStackedKey: false,
    kAudioAggregateDeviceTapAutoStartKey: true,
    kAudioAggregateDeviceSubDeviceListKey: [[kAudioSubDeviceUIDKey: outputUID as String]],
    kAudioAggregateDeviceTapListKey: [
        [kAudioSubTapDriftCompensationKey: true, kAudioSubTapUIDKey: tapDesc.uuid.uuidString]
    ],
]
var aggID = AudioObjectID(kAudioObjectUnknown)
st = AudioHardwareCreateAggregateDevice(aggDesc as CFDictionary, &aggID)
if st != noErr { fail("AudioHardwareCreateAggregateDevice failed", st) }

var frames = bufferFrames
var bufAddr = AudioObjectPropertyAddress(
    mSelector: kAudioDevicePropertyBufferFrameSize, mScope: kAudioObjectPropertyScopeGlobal,
    mElement: kAudioObjectPropertyElementMain)
st = AudioObjectSetPropertyData(aggID, &bufAddr, 0, nil, UInt32(MemoryLayout<UInt32>.size), &frames)
if st != noErr { log("could not set buffer size to \(frames) (\(st))") }

// 3. Convert whatever the tap delivers to 48 kHz interleaved float32 stereo.
var asbd = AudioStreamBasicDescription()
st = getProp(tapID, kAudioTapPropertyFormat, &asbd)
if st != noErr { fail("cannot read tap format", st) }
guard let srcFormat = AVAudioFormat(streamDescription: &asbd),
    let dstFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 48000, channels: 2, interleaved: true),
    let converter = AVAudioConverter(from: srcFormat, to: dstFormat)
else { fail("unsupported tap format \(asbd)") }
log("tap \(srcFormat.sampleRate) Hz x\(srcFormat.channelCount), buffer \(frames) frames, mute=\(mute)")

var silentCallbacks = 0
var warnedSilence = false

func writeAll(_ ptr: UnsafeRawPointer, _ count: Int) {
    var off = 0
    while off < count {
        let n = write(1, ptr + off, count - off)
        if n <= 0 { exit(0) }  // reader went away
        off += n
    }
}

var procID: AudioDeviceIOProcID?
st = AudioDeviceCreateIOProcIDWithBlock(&procID, aggID, nil) { _, inInputData, _, _, _ in
    guard let inBuf = AVAudioPCMBuffer(pcmFormat: srcFormat, bufferListNoCopy: inInputData, deallocator: nil),
        inBuf.frameLength > 0
    else { return }
    let cap = AVAudioFrameCount(Double(inBuf.frameLength) * 48000 / srcFormat.sampleRate) + 64
    guard let outBuf = AVAudioPCMBuffer(pcmFormat: dstFormat, frameCapacity: cap) else { return }
    var given = false
    var err: NSError?
    converter.convert(to: outBuf, error: &err) { _, status in
        if given {
            status.pointee = .noDataNow
            return nil
        }
        given = true
        status.pointee = .haveData
        return inBuf
    }
    let ab = outBuf.audioBufferList.pointee.mBuffers
    guard let data = ab.mData, outBuf.frameLength > 0 else { return }
    let bytes = Int(outBuf.frameLength) * 8

    if !warnedSilence {
        let f = data.assumingMemoryBound(to: Float.self)
        var peak: Float = 0
        for i in 0..<Int(outBuf.frameLength) * 2 { peak = max(peak, abs(f[i])) }
        silentCallbacks = peak == 0 ? silentCallbacks + 1 : -1_000_000
        if silentCallbacks > 48000 * 10 / 256 {
            warnedSilence = true
            log("10 s of digital silence (nothing playing, or permission granted but not yet applied: restart)")
        }
    }
    writeAll(data, bytes)
}
if st != noErr { fail("AudioDeviceCreateIOProcIDWithBlock failed", st) }

func cleanup() {
    AudioDeviceStop(aggID, procID)
    if let p = procID { AudioDeviceDestroyIOProcID(aggID, p) }
    AudioHardwareDestroyAggregateDevice(aggID)
    AudioHardwareDestroyProcessTap(tapID)
}

for sig in [SIGINT, SIGTERM] {
    signal(sig, SIG_IGN)
    let src = DispatchSource.makeSignalSource(signal: sig, queue: .main)
    src.setEventHandler {
        cleanup()
        exit(0)
    }
    src.resume()
    _ = Unmanaged.passRetained(src)
}

st = AudioDeviceStart(aggID, procID)
if st != noErr { fail("AudioDeviceStart failed", st) }

// Without System Audio Recording permission the tap just never delivers.
DispatchQueue.main.asyncAfter(deadline: .now() + 2) {
    if silentCallbacks == 0 {
        log("""
            no audio after 2 s. Grant permission: System Settings > Privacy & Security > \
            Screen & System Audio Recording > System Audio Recording Only > add the app \
            running this terminal, then restart it.
            """)
    }
}
dispatchMain()
