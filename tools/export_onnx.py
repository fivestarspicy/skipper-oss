"""make model/mobilenet_v3_small.onnx, the feature extractor both detectors need.

usage (on a laptop, or on the pi if you have the room for torch):
    python3 -m venv /tmp/onnx-venv
    /tmp/onnx-venv/bin/pip install torch torchvision onnx onnxruntime --index-url https://download.pytorch.org/whl/cpu
    /tmp/onnx-venv/bin/python tools/export_onnx.py --out ~/adswap-box/model/mobilenet_v3_small.onnx

then copy the file to ~/adswap-box/model/ on the pi if you made it elsewhere (scp works).

what it is: torchvision's ImageNet MobileNetV3-Small (BSD-3-Clause weights, downloaded on first run), with the
classifier removed so it outputs the 576-d pooled features, and the ImageNet mean/std normalization built into the
graph. input: 1x3x224x224 float RGB in [0, 1] (batch axis dynamic); pi/adswap/live.py preprocess() does the
resize/crop. this is the same export the detector was trained against; the script checks torch vs onnx agree.
"""
import argparse
from pathlib import Path

import numpy as np


def export(path: Path):
    import onnxruntime as ort
    import torch
    import torchvision

    weights = torchvision.models.MobileNet_V3_Small_Weights.DEFAULT
    net = torchvision.models.mobilenet_v3_small(weights=weights)
    net.classifier = torch.nn.Identity()  # keep the 576-d pooled features
    net.eval()
    mean, std = weights.transforms().mean, weights.transforms().std
    assert list(mean) == [0.485, 0.456, 0.406] and list(std) == [0.229, 0.224, 0.225], (mean, std)

    class Wrapped(torch.nn.Module):
        """RGB in [0, 1] -> imagenet normalization -> mobilenet."""

        def __init__(self):
            super().__init__()
            self.net = net
            self.register_buffer("mean", torch.tensor(mean).view(1, 3, 1, 1))
            self.register_buffer("std", torch.tensor(std).view(1, 3, 1, 1))

        def forward(self, x):
            return self.net((x - self.mean) / self.std)

    model = Wrapped().eval()
    x = torch.rand(1, 3, 224, 224)
    path.parent.mkdir(parents=True, exist_ok=True)
    torch.onnx.export(model, x, str(path), input_names=["image"], output_names=["features"],
                      dynamic_axes={"image": {0: "batch"}, "features": {0: "batch"}}, opset_version=17, dynamo=False)
    sess = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    with torch.no_grad():
        want = model(x).numpy()
    got = sess.run(None, {"image": x.numpy()})[0]
    err = float(np.abs(want - got).max())
    print(f"wrote {path} ({path.stat().st_size / 1e6:.1f} MB): output {got.shape}, max |torch - onnx| = {err:.2e}")
    if got.shape != (1, 576) or err > 1e-3:
        raise SystemExit("ONNX CHECK FAILED")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default=Path("pi/model/mobilenet_v3_small.onnx"), type=Path,
                    help="where to write it (default pi/model/mobilenet_v3_small.onnx, which install.sh copies)")
    export(ap.parse_args().out.expanduser())


if __name__ == "__main__":
    main()
