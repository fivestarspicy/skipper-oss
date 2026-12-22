"""skipper's runtime. this runs before any other adswap module, so before onnxruntime can be imported."""
import os

# onnxruntime's official builds (1.32 for sure) send usage events and a device id to microsoft by default. nothing about
# what's on the tv or the pi leaves the box, so that is off, always. it is only read when onnxruntime first loads.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
