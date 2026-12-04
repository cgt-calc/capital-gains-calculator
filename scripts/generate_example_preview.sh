#!/usr/bin/env bash

# Generate the example report images: a two-page teaser for the README, for
# light and dark themes, and one full-page image per page for the docs site.
# All are WebP: these pages are grey antialiased text, which PNG stores several
# times less compactly.
# Requires: ImageMagick (with Ghostscript), and Ghostscript's gs command on PATH
# (9.50 or later, for --permit-file-read), which counts the PDF's pages.
# Usage: run with no arguments.

set -euo pipefail

### --- Configuration ---------------------------------------------------------

# Source PDF and teaser image paths: one teaser for light themes, one for dark
PDF_PATH="docs/assets/example_report.pdf"
OUTPUT_PATH="docs/assets/example_report_preview.webp"
DARK_OUTPUT_PATH="docs/assets/example_report_preview_dark.webp"

# The teaser shows page 2 lying on page 1 as sheets of paper: a thin grey edge
# and a soft shadow on a transparent background. Page 1's capital gains summary
# stays in view above page 2, and the picture ends below page 2's first
# disposal in a torn paper edge. The offsets and HEIGHT follow the example
# report's layout, so check the teaser after that changes. The README shows it
# at half size.
DPI=200
TEASER_PAGE_WIDTH=1080 # each page, before its edge and shadow
EDGE_COLOR="#d0d7de"   # GitHub's border grey
EDGE_WIDTH=2
SHADOW="28x14+0+8" # opacity (%) x blur + x offset + y offset
OFFSET_X=64        # page 2's shift right; only page 1's blank margin shows
OFFSET_Y=656       # page 2's shift down, to just below page 1's capital gains summary
HEIGHT=1560        # the picture ends just below page 2's first disposal
TEAR_SEED=749      # fixes the tear's shape, so reruns give the same picture
TEAR_MIN=12        # the tear runs this many rows above the bottom at least...
TEAR_MAX=32        # ...and at most
# The tear's shadow: opacity (%) x blur + x offset + y offset
TEAR_SHADOW="22x3+0+3"
# A black shadow does not show on a dark theme, so the dark teaser adds a light
# glow around the picture: opacity (%) x blur + x offset + y offset. The blur
# stays within the picture's 20-pixel margin above the pages, and the dark
# teaser grows below the tear to fit it.
GLOW="80x9+0+4"
QUALITY=82

# Full-page images for the docs site: prefix, resolution and width.
PAGE_PREFIX="docs/assets/example_report_page"
PAGE_DPI=200
PAGE_WIDTH=1400
PAGE_QUALITY=82

### ---------------------------------------------------------------------------

# Change to project root
cd "$(dirname "${BASH_SOURCE[0]}")/.."

echo "Generating preview from '$PDF_PATH' → '$OUTPUT_PATH'"
echo "Density: ${DPI} DPI, Pages: 1-2, Page width: ${TEASER_PAGE_WIDTH}"

# Each page: flatten onto white paper, resize, draw its thin edge, then put its
# own soft shadow behind it. Page 2's shadow falls on page 1.
PAGE_STYLE=(
    -background white -alpha remove -alpha off
    -resize "$TEASER_PAGE_WIDTH"
    -bordercolor "$EDGE_COLOR" -border "$EDGE_WIDTH"
    \( +clone -background black -shadow "$SHADOW" \) +swap
    -background none -layers merge
)

# Style pages 1 and 2, move page 2 by the offsets ("!" adds them to the current
# offset), lay it over page 1 and keep the top HEIGHT rows. The tear below needs
# the picture's width, so save it to a temporary file first.
STACKED="$(mktemp "${TMPDIR:-/tmp}/example_preview.XXXXXX")"
trap 'rm -f -- "$STACKED"' EXIT
magick -density "$DPI" \
    \( "${PDF_PATH}[0]" "${PAGE_STYLE[@]}" \) \
    \( "${PDF_PATH}[1]" "${PAGE_STYLE[@]}" -repage "+${OFFSET_X}+${OFFSET_Y}!" \) \
    -background none -layers merge +repage \
    -crop "x${HEIGHT}+0+0" +repage \
    "miff:$STACKED"
WIDTH="$(magick identify -format %w "miff:$STACKED")"

# The tear runs from the right edge to the left in steps of 4 to 10 columns, each
# step moving it up or down by at most 3 rows, between TEAR_MIN and TEAR_MAX rows
# above the bottom. A small generator of our own, seeded with TEAR_SEED, gives
# the same tear in every shell; bash's $RANDOM sequence differs between versions.
seed=$TEAR_SEED
next_random() { # sets REPLY to a number from 0 to $1 - 1
    seed=$(((seed * 1103515245 + 12345) % 2147483648))
    REPLY=$(((seed >> 16) % $1))
}
x=$WIDTH
depth=$(((TEAR_MIN + TEAR_MAX) / 2))
TEAR=""
while ((x > 0)); do
    TEAR+=" ${x},$((HEIGHT - depth))"
    next_random 7
    x=$((x - 4 - REPLY))
    next_random 7
    depth=$((depth + REPLY - 3))
    depth=$((depth < TEAR_MIN ? TEAR_MIN : depth > TEAR_MAX ? TEAR_MAX : depth))
done
TEAR+=" 0,$((HEIGHT - depth))"

# Keep only the part above the tear: DstIn multiplies the picture's opacity by
# the mask's, so the transparent margins stay transparent. Draw the pages' edge
# along the tear, kept to where there was picture, so the tear shows on GitHub's
# dark theme, where the shadow cannot. Then put a faint, tight shadow under the
# whole picture, which shows below the tear on the light theme, crop back to the
# picture's size and write the WebP with transparency. The encoder's slowest
# method saves a few KB at the same quality. Then put the white glow behind
# that picture, crop the top and sides back and write the dark teaser, keeping
# the rows below so the glow under the tear fades out instead of ending in a line.
magick "miff:$STACKED" \
    \( +clone -alpha transparent -fill white -draw "polygon 0,0 ${WIDTH},0${TEAR}" \) \
    -compose DstIn -composite \
    \( "miff:$STACKED" -alpha transparent -fill none -stroke "$EDGE_COLOR" \
    -strokewidth "$EDGE_WIDTH" -draw "polyline${TEAR}" \
    "miff:$STACKED" -compose DstIn -composite \) \
    -compose Over -composite \
    \( +clone -background black -shadow "$TEAR_SHADOW" \) +swap \
    -background none -layers merge \
    -crop "${WIDTH}x${HEIGHT}+0+0" +repage \
    -quality "$QUALITY" -define webp:method=6 \
    -strip \( +clone -write "$OUTPUT_PATH" +delete \) \
    \( +clone -background white -shadow "$GLOW" \) +swap \
    -background none -layers merge \
    -crop "${WIDTH}x+0+0" +repage \
    "$DARK_OUTPUT_PATH"

echo "✅ Previews generated: $OUTPUT_PATH and $DARK_OUTPUT_PATH"
echo "👀 Check the teaser; if the report layout moved, adjust OFFSET_X, OFFSET_Y or HEIGHT in the script."

echo
echo "Generating full-page images from '$PDF_PATH' → '${PAGE_PREFIX}N.webp'"
echo "Density: ${PAGE_DPI} DPI, Width: ${PAGE_WIDTH}, Quality: ${PAGE_QUALITY}"

# Render every page: flatten onto white, resize to a fixed width, write WebP.
# The docs refer to pages from one, so -scene starts the %d numbering there.
# Write to a temporary directory first: some ImageMagick builds (7.1.2-36) read
# only the first page of a PDF, and the old images must survive that.
PAGES_DIR="$(mktemp -d "${TMPDIR:-/tmp}/example_pages.XXXXXX")"
trap 'rm -rf -- "$STACKED" "$PAGES_DIR"' EXIT
magick -density "$PAGE_DPI" "$PDF_PATH" \
    -background white -alpha remove -alpha off \
    -resize "$PAGE_WIDTH" \
    -quality "$PAGE_QUALITY" \
    -scene 1 \
    -strip "$PAGES_DIR/${PAGE_PREFIX##*/}%d.webp"

RENDERED=("$PAGES_DIR"/*.webp)
PDF_PAGES="$(gs -q -dNODISPLAY --permit-file-read="$PDF_PATH" -c "($PDF_PATH) (r) file runpdfbegin pdfpagecount = quit")"
# Compare as text, so anything but the expected number, such as an error, fails.
if [[ "${#RENDERED[@]}" != "$PDF_PAGES" ]]; then
    echo "❌ ImageMagick rendered ${#RENDERED[@]} of the PDF's ${PDF_PAGES} pages; the existing page images are unchanged." >&2
    exit 1
fi

# Drop images from a previous run so a shorter report leaves no stale pages behind.
rm -f "${PAGE_PREFIX}"*.webp
mv -- "${RENDERED[@]}" "$(dirname "$PAGE_PREFIX")/"

echo "✅ Page images generated: ${#RENDERED[@]} pages"
