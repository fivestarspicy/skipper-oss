# Other people's work in Skipper

Skipper's own code and its trained detector (`model.npz`, `model_ctx.npz`, `model_fast.npz`, `model_memory.npz`) are under the [AGPL](LICENSE). These parts come from other people and keep their own terms, all of which allow use alongside the AGPL.

| what | where | terms |
| --- | --- | --- |
| MobileNetV3-Small ImageNet weights, from torchvision | `pi/model/mobilenet_v3_small.onnx`, converted with `tools/export_onnx.py` | BSD-3-Clause, below |
| Moraine Lake photo, by Stephan ([source](https://commons.wikimedia.org/wiki/File:Moraine_Lake_17092005.jpg)) | `pi/assets/default-cover.jpg`, `site/img/cover.jpg`, `site/img/og.png` | Public domain |
| TweetNaCl.js 1.0.3 ([source](https://github.com/dchest/tweetnacl-js)) | `image/rootfs/usr/local/lib/skipper-setup/web/nacl.js`, on the SD card image's setup page | Public domain (Unlicense) |
| Inter font | `site/fonts/`, and the SD card image's setup screens | SIL Open Font License 1.1, in `site/fonts/LICENSE-Inter.txt` |
| JetBrains Mono font | `site/fonts/`, and the SD card image's setup screens | SIL Open Font License 1.1, in `site/fonts/LICENSE-JetBrainsMono.txt` |

The Python packages in `requirements.txt` and the system packages are downloaded during install, and each comes with its own license.

## torchvision

```
BSD 3-Clause License

Copyright (c) Soumith Chintala 2016,
All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

* Redistributions of source code must retain the above copyright notice, this
  list of conditions and the following disclaimer.

* Redistributions in binary form must reproduce the above copyright notice,
  this list of conditions and the following disclaimer in the documentation
  and/or other materials provided with the distribution.

* Neither the name of the copyright holder nor the names of its
  contributors may be used to endorse or promote products derived from
  this software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
```
