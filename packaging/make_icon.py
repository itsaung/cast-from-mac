"""Draw the CastMyMac app icon and package it as an ICNS file."""

from pathlib import Path
from struct import pack

from AppKit import NSBitmapImageRep, NSData, NSImage, NSPNGFileType

ICON = Path(__file__).with_name("CastMyMac.icns")

# The A1 vintage TV, inset into a transparent macOS app icon canvas.
ARTWORK = """<svg xmlns="http://www.w3.org/2000/svg"
              width="{pixels}" height="{pixels}" viewBox="0 0 256 256">
  <g transform="translate(13 13)">
    <rect width="230" height="230" rx="50" fill="#F8EAD0"/>
    <path d="M83 40l32 34 34-34" fill="none" stroke="#46541F"
          stroke-width="8" stroke-linecap="round" stroke-linejoin="round"/>
    <path d="M66 76q49-7 98 0c25 3 35 17 39 42l3 32c2 31-12 47-39 50
             q-53 5-104 0c-28-3-41-19-39-50l3-32c4-26 14-39 39-42Z"
          fill="#ED5F0C"/>
    <path d="M71 92q44-5 88 0c16 2 23 11 25 28l2 20c1 17-7 27-24 30
             q-47 5-94 0c-17-3-25-13-24-30l2-20c2-17 9-26 25-28Z"
          fill="#46541F"/>
    <path d="M100 111q0-5 5-2l30 18q5 3 0 6l-30 18q-5 3-5-2Z"
          fill="#FFF1D6"/>
    <circle cx="115" cy="185" r="6" fill="#FFF1D6"/>
  </g>
</svg>
"""


def draw_icon(pixels):
    svg = ARTWORK.format(pixels=pixels).encode("utf-8")
    image = NSImage.alloc().initWithData_(NSData.dataWithBytes_length_(svg, len(svg)))
    tiff = image.TIFFRepresentation()
    bitmap = NSBitmapImageRep.imageRepWithData_(tiff)
    if (bitmap.pixelsWide(), bitmap.pixelsHigh()) != (pixels, pixels):
        raise RuntimeError(f"Unexpected raster size for {pixels}px icon")
    return bitmap.representationUsingType_properties_(NSPNGFileType, {})


def main():
    # ICNS element types for PNG data at each standard pixel size.
    types = {16: b"icp4", 32: b"icp5", 64: b"icp6", 128: b"ic07",
             256: b"ic08", 512: b"ic09", 1024: b"ic10"}
    elements = bytearray()
    for pixels, element_type in types.items():
        png = bytes(draw_icon(pixels))
        elements.extend(pack(">4sI", element_type, 8 + len(png)))
        elements.extend(png)
    ICON.write_bytes(pack(">4sI", b"icns", 8 + len(elements)) + elements)


if __name__ == "__main__":
    main()
