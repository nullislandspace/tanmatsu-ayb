#!/usr/bin/env python3
"""Parse SWF header and tag structure, summarize features used."""
import sys, zlib, struct
from collections import Counter

TAG_NAMES = {
    0: "End", 1: "ShowFrame", 2: "DefineShape", 4: "PlaceObject", 5: "RemoveObject",
    6: "DefineBits(JPEG)", 7: "DefineButton", 8: "JPEGTables", 9: "SetBackgroundColor",
    10: "DefineFont", 11: "DefineText", 12: "DoAction", 13: "DefineFontInfo",
    14: "DefineSound", 15: "StartSound", 17: "DefineButtonSound", 18: "SoundStreamHead",
    19: "SoundStreamBlock", 20: "DefineBitsLossless", 21: "DefineBitsJPEG2",
    22: "DefineShape2", 23: "DefineButtonCxform", 24: "Protect", 26: "PlaceObject2",
    28: "RemoveObject2", 32: "DefineShape3", 33: "DefineText2", 34: "DefineButton2",
    35: "DefineBitsJPEG3", 36: "DefineBitsLossless2", 37: "DefineEditText",
    39: "DefineSprite", 43: "FrameLabel", 45: "SoundStreamHead2", 46: "DefineMorphShape",
    48: "DefineFont2", 56: "ExportAssets", 57: "ImportAssets", 58: "EnableDebugger",
    59: "DoInitAction", 60: "DefineVideoStream", 61: "VideoFrame", 62: "DefineFontInfo2",
    64: "EnableDebugger2", 65: "ScriptLimits", 66: "SetTabIndex", 69: "FileAttributes",
    70: "PlaceObject3", 71: "ImportAssets2", 73: "DefineFontAlignZones",
    74: "CSMTextSettings", 75: "DefineFont3", 76: "SymbolClass", 77: "Metadata",
    78: "DefineScalingGrid", 82: "DoABC", 83: "DefineShape4", 84: "DefineMorphShape2",
    86: "DefineSceneAndFrameLabelData", 87: "DefineBinaryData", 88: "DefineFontName",
    89: "StartSound2", 90: "DefineBitsJPEG4", 91: "DefineFont4",
}

SOUND_FMT = {0: "uncompressed", 1: "ADPCM", 2: "MP3", 3: "uncompressed-le", 6: "Nellymoser", 11: "Speex"}
RATES = {0: 5512, 1: 11025, 2: 22050, 3: 44100}

class BitReader:
    def __init__(self, data, pos=0):
        self.data, self.pos, self.bit = data, pos, 0
    def ub(self, n):
        v = 0
        for _ in range(n):
            byte = self.data[self.pos]
            v = (v << 1) | ((byte >> (7 - self.bit)) & 1)
            self.bit += 1
            if self.bit == 8:
                self.bit = 0
                self.pos += 1
        return v
    def sb(self, n):
        v = self.ub(n)
        if v & (1 << (n - 1)):
            v -= 1 << n
        return v

def analyze(path):
    raw = open(path, "rb").read()
    sig, ver = raw[:3].decode("latin1"), raw[3]
    file_len = struct.unpack("<I", raw[4:8])[0]
    if sig == "CWS":
        body = zlib.decompress(raw[8:])
        comp = "zlib"
    elif sig == "FWS":
        body = raw[8:]
        comp = "none"
    else:
        print(f"{path}: unknown signature {sig!r}")
        return
    br = BitReader(body)
    nbits = br.ub(5)
    xmin, xmax, ymin, ymax = (br.sb(nbits) for _ in range(4))
    pos = br.pos + (1 if br.bit else 0)
    frame_rate = body[pos + 1] + body[pos] / 256.0
    frame_count = struct.unpack("<H", body[pos + 2:pos + 4])[0]
    pos += 4

    print(f"=== {path} ===")
    print(f"  signature={sig} version={ver} compression={comp}")
    print(f"  file_len={file_len} (raw {len(raw)}, decompressed body {len(body)})")
    print(f"  stage={(xmax - xmin) / 20:.0f}x{(ymax - ymin) / 20:.0f} px, "
          f"{frame_rate:.2f} fps, {frame_count} frames "
          f"({frame_count / frame_rate:.1f} s)")

    counts = Counter()
    sizes = Counter()
    notes = []
    action_bytes = 0
    sound_info = None
    stream_info = None
    while pos + 2 <= len(body):
        tag_cl = struct.unpack("<H", body[pos:pos + 2])[0]
        tag, length = tag_cl >> 6, tag_cl & 0x3F
        pos += 2
        if length == 0x3F:
            length = struct.unpack("<I", body[pos:pos + 4])[0]
            pos += 4
        payload = body[pos:pos + length]
        name = TAG_NAMES.get(tag, f"Unknown{tag}")
        counts[name] += 1
        sizes[name] += length
        if tag == 12:
            action_bytes += length
        elif tag == 14 and len(payload) >= 7:  # DefineSound
            flags = payload[2]
            sound_info = (SOUND_FMT.get(flags >> 4, f"fmt{flags>>4}"),
                          RATES[(flags >> 2) & 3],
                          16 if flags & 2 else 8, "stereo" if flags & 1 else "mono")
        elif tag in (18, 45) and len(payload) >= 4:  # SoundStreamHead(2)
            f = payload[1]
            stream_info = (SOUND_FMT.get(f >> 4, f"fmt{f>>4}"),
                           RATES[(f >> 2) & 3],
                           16 if f & 2 else 8, "stereo" if f & 1 else "mono")
        elif tag == 60:
            notes.append("EMBEDDED VIDEO STREAM (DefineVideoStream)")
        elif tag == 82:
            notes.append("ActionScript 3 (DoABC)")
        pos += length
        if tag == 0:
            break

    print("  tag usage (count, total bytes):")
    for name, c in sorted(counts.items(), key=lambda x: -sizes[x[0]]):
        print(f"    {name:24s} x{c:<5d} {sizes[name]:>9d} B")
    if action_bytes:
        print(f"  DoAction total: {action_bytes} B of AVM1 bytecode")
    if stream_info:
        print(f"  streaming sound: {stream_info[0]} {stream_info[1]} Hz "
              f"{stream_info[2]}-bit {stream_info[3]}")
    if sound_info:
        print(f"  event sound(s): {sound_info[0]} {sound_info[1]} Hz "
              f"{sound_info[2]}-bit {sound_info[3]}")
    for n in notes:
        print(f"  NOTE: {n}")
    print()

for p in sys.argv[1:]:
    analyze(p)
