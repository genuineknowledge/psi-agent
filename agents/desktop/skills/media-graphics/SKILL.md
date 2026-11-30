---
name: media-graphics
description: "Image/video/graphics processing: ray tracing, rendering, segmentation, video frames, gcode, physics (MuJoCo). Use when the task involves pixels, frames, 3D scenes, or visual output."
---
# Environment & Tooling
* Install missing dependencies (e.g., OpenCV, Pillow, numpy) into an isolated environment: `uv venv && uv pip install opencv-python pillow numpy`, then run your scripts with that interpreter (`uv run script.py`). If pip reports an externally-managed environment (PEP 668), that guard is deliberate — the distro owns the system `site-packages` and overwriting it can break system tools. Create a venv instead; do **not** reach for `--system` or pip's system-packages override flag.
* Probe for inspection tools (`file`, `xxd`, `gdb`) before relying on them. When one is missing, substitute with `od`, `readelf`, `nm`, `objdump`, `strings`, or a Python script.
* Always run scripts end-to-end to catch runtime import errors; syntax checks alone are insufficient.

# Reverse Engineering Graphics Binaries
* **First, look for a source or binary the user left next to the image before reconstructing from pixels.** For a request like "reproduce this rendered image with a program", the original renderer may still be around as a compiled binary, an ELF, a `.s` file, or readable strings: `ls -la`, `file *`, `strings`. If such a file exists in the user's folder, disassembling it for exact scene constants is far faster and more accurate than reverse-engineering geometry and lighting from the image, which can take dozens of fitting iterations. Reconstructing from pixels alone is the fallback when no source or binary is available, not the default.
* **Batch the extraction — do NOT read the disassembly one function per command.** A common time-sink is dumping `objdump -d` once and then paging through it function by function over many turns. Instead, in one or two commands: dump `.rodata` (`objdump -s -j .rodata`) AND the full disassembly to a file, decode every rodata float with one `struct.unpack` loop, and slice out every function you need (the entry point, the trace and intersect functions, shading and shadow tests, the image writer) in a single `sed`/`awk` pass. Aim to have all scene constants and control flow in hand within a handful of turns.
* **Start writing the program once the scene constants are in hand.** Reading a binary and never emitting the file the user asked for does not finish the task. Compile with the command they gave, or with an ordinary `cc` when they did not, and render a first complete draft before polishing.
* Extract scene constants directly from `.rodata` using `objdump` and decode hex to floats via Python `struct.unpack` rather than guessing numerically.
* Replicate the binary's exact arithmetic: use single-precision (`sqrtf`), preserve operation order, and match float-to-byte quantization exactly (e.g., `int(scale * c)`) to avoid off-by-one pixel errors. Note the original may render at a supersampled resolution (e.g. `800*SS x 600*SS`) and any comparison against it is made on whatever the original actually wrote — match its actual output dimensions, not the nominal target.
* Debug pixel mismatches by running `cmp -l` on outputs, mapping byte offsets to (row, col) coordinates, and disassembling the specific pixel's execution path.
* Minimize C source size by inlining vector math, omitting non-essential headers, and continuously checking the compressed size against the cap (`cat image.c | gzip | wc -c`). When a size limit is given, it exists to force an algorithmic solution — do NOT embed pixel data or large constant tables.
* **Match the invocation and output path the user specified.** Re-read the user's requirements for the compile command and flags (e.g. `gcc -static ... -lm`), the exact output filename and location (e.g. `reconstructed.ppm` in the working directory), and whether the program may read the original image. Follow those as written, and if the user said or confirmed that the program must work without the source image, do not read it. If any of these is unclear, ask instead of guessing. A program that writes a different path than the one requested, or reads an input it was told not to read, does not meet the request regardless of pixel accuracy.

# Video Analysis & Computer Vision
* Never trust container metadata for frame counts; iterate until `cap.read()` returns False.
* Establish a robust background reference using the first frame, a running median, or MOG2 background subtraction.
* Isolate subjects using grayscale differencing, blurring, thresholding, and morphological operations (open/dilate).
* Filter false positives by enforcing plausible bounding box dimensions and temporal centroid continuity across frames.
* Detect vertical state changes (e.g., jumping) by tracking the bounding box bottom-y coordinate, smoothing the signal, and identifying sustained deviations from a grounded baseline.

# Video OCR & Text Extraction
* Install downloaders via pip to avoid HTTP 403 errors from outdated package managers. Cap downloads at 720p to optimize processing speed without losing legibility.
* Crop video frames to the exact text region using `ffmpeg` before applying OCR to reduce noise and processing time.
* Use Tesseract with appropriate page segmentation modes (e.g., PSM 6 for uniform blocks, PSM 4 for mixed content). Avoid aggressive thresholding on clean terminal text.
* Deduplicate scrolling text using sliding-window line comparisons. Preserve all typos and parser artifacts verbatim.
* Process frames in fixed-size chunks and persist intermediate results to survive session timeouts.

# 3D Data & Physics Optimization
* Parse 3D toolpaths by filtering for positive relative extrusion deltas rather than absolute coordinates.
* Project unaligned 3D point clouds onto a readable 2D plane using PCA/SVD (top two principal components).
* Optimize physics simulations by profiling bottlenecks first. Reduce per-iteration costs (e.g., switching solver types or matrix density) rather than altering physical parameters (timestep, integrator) which breaks strict tolerances.
* Validate performance optimizations by averaging multiple runs to smooth out timing outliers.
