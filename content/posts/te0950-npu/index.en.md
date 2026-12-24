---
weight: 1
title: "FPGA: Setting up the NPU on the TE0950 | Vitis platform 2026.2"
date: 2026-12-22T15:00:00+00:00
lastmod: 2026-12-24T12:40:00+00:00
draft: false
author: "Jack Bonnell"
authorLink: "https://jackbonnell.dev"
description: "Getting the NPU running on the Trenz TE0950, from the Vivado platform through to sending a photo from a PC."
images: ["/te0950-npu/block_design_view.png"]

tags: ["fpga", "vivado", "vitis", "versal", "blog"]
categories: ["general"]

lightgallery: true

toc:
  enable: false
  auto: false

share:
  enable: false
---

<div class="about-card">
These last few weeks I have been getting the NPU running on the Trenz TE0950. On the Ultra96 I used a DPU in the programmable logic. This Versal uses the NPU on the AI Engine tiles. I built a platform for that NPU, put Linux on the board, loaded a detector, and sent pictures from my PC over Ethernet.

# Overview

Same board as the camera posts. **TE0950-03**, Versal VE2302, 8 GB of DDR. I used **Vivado / Vitis 2026.2** for the hardware and **AMD EDF** for Linux. UART is on **J2** at 115200. The board boots from the SD card.

Once it was up, a photo went like this: the PC sends the picture, the processor shrinks it to 640×640, the NPU finds the objects, and the PC draws the boxes.

```text
PC photo
  → Ethernet
  → TE0950
  → NPU
  → boxes back to the PC
```

Install the Trenz **board files** first (**Tools → Settings → Board Repository**) so the TE0950 shows up under Boards. They are on the [Trenz board part files](https://wiki.trenz-electronic.de/display/PD/TE+Board+Part+Files) page and in the [Xilinx board store](https://github.com/Xilinx/XilinxBoardStore). You also need the NPU IP and [Vitis AI 6.3](https://github.com/amd/Vitis-AI/tree/release/6.3).

# Step 1: Creating the hardware

I made a new Vivado project on the TE0950 and started the block design from the board-based [Versal extensible platform](https://github.com/xflorentw/TE0950_Designs/tree/main/04_AMD_Vivado_Custom_Configurable_Example/Versal_Extensible_Embedded_Platform_Board). AMD’s part-based example is in the [Xilinx CED store](https://github.com/Xilinx/XilinxCEDStore/tree/2026.2/ced/Xilinx/IPI/Versal_Extensible_Embedded_Platform_Part). That design already has the processor, memory, clocks, and a place for Vitis to add blocks later. I turned the AI Engine on for the NPU.

<div class="block-design-img">
  {{< image src="/te0950-npu/block_design_view.png" alt="TE0950 NPU block design" title="TE0950 NPU block design" >}}
</div>

The design has:

* The processor, SD, UART, and Ethernet from the Trenz preset
* The DDR memory
* The AI Engine, with a control path back to the processor
* Clocks and resets for the blocks Vitis adds later

I validated the design, generated the device image, and exported the hardware for Vitis.

# Step 2: Building Linux

I built Linux with **AMD EDF 26.11** in the EDF Ubuntu container. The sources are in the [EDF manifests](https://github.com/Xilinx/yocto-manifests), and the release notes are in the [EDF docs](https://edf.docs.amd.com/en/v26.11/).

I generated the board description from the Vivado export, and passed in the Trenz board file so the board devices were included.

```bash
sdtgen -xsa TE0950_npu.xsa \
  -dir sdt_out \
  -user_dts TE0950.dtsi \
  -zocl enable
```

Then I started the EDF build environment and made a machine for this board:

```bash
source edf-init-build-env build
gen-machine-conf parse-sdt \
  --hw-description sdt_out \
  --machine-name versal-te0950-sdt \
  -O sources/meta-te0950/conf/machine
bitbake-layers add-layer sources/meta-te0950
```

I added these lines to `build/conf/local.conf`. They put XRT and the AI Engine driver on the image, set the console to **J2** at 115200, and put the root filesystem on `/dev/mmcblk1p2`.

```text
# TE0950
MACHINE ?= "versal-te0950-sdt"

IMAGE_INSTALL:append = " xrt"
IMAGE_INSTALL:append = " xrt-dev"
IMAGE_INSTALL:append = " ai-engine-driver"
IMAGE_INSTALL:append = " ai-engine-driver-dev"
IMAGE_INSTALL:append = " libsysfs"
IMAGE_INSTALL:append = " sysfsutils"

KERNEL_CMDLINE_EXTRA = "console=ttyAMA0,115200"
KERNEL_CMDLINE_EXTRA .= " clk_ignore_unused"
KERNEL_CMDLINE_EXTRA .= " root=/dev/mmcblk1p2"
KERNEL_CMDLINE_EXTRA .= " rw rootwait cma=1024M"
```

XRT is the runtime Linux uses to talk to the accelerator. The AI Engine driver is what the NPU needs on the board.

I built the device tree and the boot file, then the disk image:

```bash
MACHINE=versal-te0950-sdt bitbake device-tree
MACHINE=versal-te0950-sdt bitbake xilinx-bootbin
MACHINE=amd-cortexa72-common \
  bitbake edf-linux-disk-image
```

I wrote the `.wic` to the SD card, set the boot switch for SD, and logged in on J2. Ethernet was up, and the root filesystem was on the card.

# Step 3: Adding the NPU

Vitis AI ships the NPU as a VSS file. I downloaded the 32-tile one for this chip. The model in the next step has to be compiled for that same NPU.

```bash
cd Vitis-AI/versal_ve
source npu_ip/settings.sh \
  VE2302_NPU_IP_O00_A032_M1
```

The file I added is `npu_aieml_vss/vss_npu_aieml_O0.vss`, under `npu_ip/VE2302_NPU_IP_O00_A032_M1`.

In Vitis I opened **File → New Component → Integration Project**. On **Build Output** I chose **Hardware Design (Fixed XSA)**. On **Input Selection** I added:

* `TE0950_npu.xsa` from step 1, under **XSA / XPFM**
* the VSS file, under **VSS Files**
* `system.cfg` from the IP `link` folder, under **V++ Config Files**

I copied that `link` folder first, because `system.cfg` uses the constraints beside it. This board calls its memory `DDR`. In the copied file I pointed the two NPU memory ports at `DDR`, and I removed the lines that named `AIE_DDR`.

In the Flow Navigator I selected the integration project and opened **Hardware**. Under **LINK-integration_platform** I clicked **Build**. That places the NPU and writes the fixed hardware. Then, in the package settings, I set the kernel image and the root filesystem from the EDF build and clicked **Build Package**.

This step takes a while. Packaging writes the boot image and the NPU overlay. I kept the overlay on the card. The boot file that ran is the one that starts the NPU as Linux comes up.

# Step 4: Compiling a model

The snapshot is built on the PC, in the Vitis AI container, for the same 32-tile NPU, `VE2302_NPU_IP_O00_A032_M1`.

The compiler is in [Vitis AI 6.3](https://github.com/amd/Vitis-AI/tree/release/6.3/versal_ve). I cloned that branch and worked in `versal_ve`.

```bash
git clone -b release/6.3 \
  https://github.com/amd/Vitis-AI.git
```

SSD at a large input ran at around 150 to 170 ms on the NPU. [YOLOX-s](https://github.com/Megvii-BaseDetection/YOLOX) at 640 was about 30 ms on the NPU, and about 65 ms for the whole board.

I started the container from `versal_ve`. The first start pulls the image.

```bash
cd Vitis-AI/versal_ve
pwd
./docker/run.bash \
  --acceptLicense \
  --noFpga --noGpu
```

The container opens in `/home/demo`, with the YOLOX example, the YOLOX-s weights, and `assets/dog.jpg`.

I selected the same 32-tile NPU. The download from the previous step is already in place.

```bash
source npu_ip/settings.sh \
  VE2302_NPU_IP_O00_A032_M1
```

Then I ran the example. `s` is YOLOX-s, the input is 640×640, and `--save_result` writes the boxes. The first run converts the network and writes the snapshot. It took a couple of minutes.

```bash
cd /home/demo/YOLOX
export VAISW_SNAPSHOT_DIRECTORY=snapshot.yolox_s
./run assets/dog.jpg s --save_result
```

The log showed input `1x3x640x640`, `snapshot dumped for VE2302_NPU_IP_O00_A032_M1`, and the network running on the NPU.

The snapshot is `snapshot.yolox_s`. The container is removed on exit, so I copied the folder into the Vitis AI tree, which is mounted at the path `pwd` printed.

```bash
cp -a /home/demo/YOLOX/snapshot.yolox_s \
  /home/me/Vitis-AI/versal_ve/
```

Use your own path. The board loads `embedded_export` from that snapshot, with the runtime libraries from the same Vitis AI install.

# Step 5: The SD card

I wrote the finished image to the card with balenaEtcher. On the boot partition I kept:

* `BOOT.BIN`
* `npu.xclbin`
* `npu-yolox.tgz`, the YOLOX snapshot
* `npu-vartml.tgz`, the runtime

<div class="sd-flash-img">
  {{< image src="/fpga-test-pattern-generator-pipeline/flash_sd_card.png" alt="Flashing SD Card with Etcher" title="Using balenaEtcher to flash the .wic image to an SD card" >}}
</div>

Then I put the card in the board and powered on with the serial cable on J2.

# Step 6: First boot

I logged in on J2 as `amd-edf`, with the password `petalinux`. I unpacked the snapshot and the runtime from `/boot`:

```bash
tar -xzf /boot/npu-yolox.tgz -C ~
tar -xzf /boot/npu-vartml.tgz -C ~
```

The server is [npu-server.zip](/te0950-npu/npu-server.zip). I copied that one file to the board. On my bench the address was `192.168.8.195`.

```powershell
scp npu-server.zip amd-edf@192.168.8.195:~/
```

On the board I unpacked it and started the server:

```bash
mkdir -p ~/npu/ip_infer
python3 -m zipfile -e ~/npu-server.zip ~/npu/ip_infer
. ~/npu/vartml/env.sh
cd ~/npu/ip_infer
python3 server.py --snapshot ~/snapshot_yolox
```

It listens on port 8080. Leave that terminal open while pictures are sent.

# Step 7: Sending a picture from the PC

On the PC I ran [client.py](/te0950-npu/client.py).

```powershell
pip install pillow numpy opencv-python
python client.py --host 192.168.8.195 photo.jpg
```

Use the IP address of your board. On my bench it was `192.168.8.195`.

The client saves a side-by-side picture: the original on the left, the detections on the right, with the timings along the top.

<div class="dpu-img">
  {{< image src="/te0950-npu/photo_viz.jpg" alt="YOLOX detections on a street photo" title="YOLOX on the TE0950 NPU" >}}
</div>

A video is the same command, with a clip in place of the photo. The client opens a live window, draws the boxes as each frame comes back, and writes a video when it finishes. Press `q` in that window if you want to stop early.

```powershell
python client.py --host 192.168.8.195 clip.mp4
```

<div class="dpu-img">
  {{< image src="/te0950-npu/video_frame.jpg" alt="YOLOX detections on a video frame" title="YOLOX on a video frame" >}}
</div>

On a short clip the NPU stayed around 30 ms a frame. The trip from the PC and back was longer, closer to 100 ms, because each frame is sent over the network.

# After a reboot

The server is already on the board. After a reboot, start it again:

```bash
. ~/npu/vartml/env.sh
cd ~/npu/ip_infer
python3 server.py --snapshot ~/snapshot_yolox
```

Then send pictures from the PC.

# Acknowledgements

Thanks to [Sundance](https://www.sundance.com) for lending me the TE0950 board for this bring-up.

</div>
