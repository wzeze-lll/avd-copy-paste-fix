# avd-copy-paste-fix

在 macOS 上修复 Android 模拟器里 **⌘V / ⌘C 不工作**的问题。

原因不是剪贴板同步，而是模拟器系统镜像的键盘布局 `qwerty.kl` 少了 `Ctrl` 和 `Meta`
两个修饰键的映射：Mac 上按 ⌘V，模拟器发给 guest 的是 `KEY_LEFTCTRL + KEY_V`，
但 Ctrl 在 keylayout 里查不到，被 InputReader 丢弃，Android 只看到一个孤立的 `V`，
于是"粘贴"变成输入字母 `v`。

这个仓库提供两种修法：

1. **改系统镜像（永久）**：把 `key 29 CTRL_LEFT` / `key 125 META_LEFT` 写进
   vendor 分区里的 `qwerty.kl`。Wipe Data、新建 AVD 都不受影响。
2. **IDC 覆盖（临时，见文末）**：不改镜像，在 `/data` 里放一个 IDC 覆盖；
   重启不丢，但 Wipe Data 会清掉。

## 适用环境

在以下环境实测：

- macOS（Apple Silicon），Android Emulator 37.3.10
- AVD：Android 12 / API 31 / arm64，AOSP `default` 系统镜像
- 镜像路径示例：
  `~/Library/Android/sdk/system-images/android-31/default/arm64-v8a/system.img`

其他 AOSP 镜像如果 `/vendor/usr/keylayout/qwerty.kl` 也缺少 `key 29` / `key 125`，
需另行核对分区布局、键值和校验机制。先跑 `--dry-run`，通过静态检查也不代表启动与快捷键已验证。

## 依赖

- Python 3.8+，只用标准库，不需要 pip 安装任何东西
- Android SDK / platform-tools（`adb`）
- 脚本默认路径是 macOS 的 `~/Library/Android/sdk/...`；其他系统把镜像路径作为参数传进去即可
- 需要写权限的系统镜像；操作前请确保模拟器已经关闭

## 为什么改 system.img，不是 vendor.img

很多教程会说去改 `vendor.img`，但这个镜像启用了 DynamicPartition：

```bash
adb shell cat /sys/block/dm-3/slaves     # -> vda2
adb shell ls -l /dev/block/by-name/vendor # -> vde1 (vendor.img)
```

`/vendor` 实际挂载的是 **system.img 里 super 分区的 vendor 逻辑分区**（vda2）。
根目录的 `vendor.img`（vde1）虽然被内核枚举，但没有被挂载，改它不生效。

脚本会自动处理：

- GPT 里有 `super`：解析 super 的 LP metadata，找到 `vendor` 逻辑分区；
- 否则：直接使用 GPT 的 `vendor` 分区。

## 用法

```bash
git clone https://github.com/wzeze-lll/avd-copy-paste-fix.git
cd avd-copy-paste-fix

IMG="$HOME/Library/Android/sdk/system-images/android-31/default/arm64-v8a/system.img"

# 1. 只读检查：确认找得到 vendor ext4 和 qwerty.kl
python3 patch_vendor_keylayout.py "$IMG" --dry-run

# 2. 关掉模拟器，然后打补丁（--backup 会另存一份完整镜像，4GB 左右）
adb emu kill
python3 patch_vendor_keylayout.py "$IMG" --apply --backup

# 3. 冷启动模拟器，按下面的"验证"
```

脚本做的事：

- 定位 `qwerty.kl`（本镜像里是 inode 672、2430 字节、单数据块）；
- 在 `key 54 SHIFT_RIGHT` 后插入两行：

  ```
  key 29    CTRL_LEFT
  key 125   META_LEFT
  ```

- 同时把文件顶部一行注释改短相同的字节数，**保持文件 2430 字节不变**；
- 只覆写那一个 4 KiB 数据块。inode、目录项、块位图、ext4 校验和、super 的
  LP metadata 都不会被改动；
- 写后重新解析镜像读回校验，并确认目标数据块内其余字节没有变化；没有执行全盘前后比对。
- 按实际 `key 29` / `key 125` 映射识别状态；已有一项时只补另一项，两项齐全时退出，冲突或重复映射会拒绝修改。注释中的名称不算映射。

> 模拟器运行时不要改镜像。`adb emu kill` 后等几秒再启动，
> 否则会遇到 "Running multiple emulators with the same AVD"。

> 如果之前用 `-writable-system` 启动过模拟器，AVD 目录里可能留下
> `system.img.qcow2` / `vendor.img.qcow2`。它们会盖住基础镜像，导致补丁"不生效"。
> 打补丁前先检查 `~/.android/avd/<AVD>.avd/`，把这两个文件挪走（改名备份）。

## 验证

```bash
adb root

# 文件里应该有新加的两行
adb shell grep -nE 'CTRL_LEFT|META_LEFT' /vendor/usr/keylayout/qwerty.kl

# 应该显示 KeyLayoutFile: /vendor/usr/keylayout/qwerty.kl
adb shell 'dumpsys input | grep -A10 qwerty2 \
  | grep -E "KeyLayoutFile|ConfigurationFile"'
```

然后在宿主上复制一段文字，点一下模拟器窗口（让它获得焦点），按 **⌘V**。
注意不是 Ctrl+V：Qt 把宿主 Cmd 映射成 Android Ctrl，物理 Ctrl 会被映射成 Meta，
按 Ctrl+V 什么都不会发生。

## 恢复

```bash
python3 patch_vendor_keylayout.py "$IMG" --restore system.img.bak.YYYYMMDD-HHMMSS
# 或者直接 cp 回备份
```

## 注意

- 修改的是 SDK 共享系统镜像，所有使用该 system image 的 AVD 都会受影响。
- 用同一个 system image 新建的 AVD 也会继承补丁；Wipe Data 只清 `/data` 里的 IDC，
  不会影响镜像层。
- `sdkmanager` 更新 system-images 包会覆盖补丁，需要重跑脚本；不要拿旧镜像的备份
  去覆盖新版本镜像。
- 修改前务必备份；不同镜像/不同 API 的布局可能不同，先用 `--dry-run`。
- 部分镜像启用了严格的 dm-verity/AVB 校验，改完可能拒绝启动；本仓库只在 AOSP
  `default` 镜像上实测，启动失败就用备份恢复。
- 脚本只处理单 extent、单 4 KiB 数据块、inode 在 group 0 的 `qwerty.kl`；
  同时拒绝多层 extent 树、空洞、未初始化 extent 和其他 block device 的 LP 映射。布局不同会在解析阶段停止。
- 仅供本地开发和逆向调试使用。

## 附：不改镜像的 IDC 方案

在模拟器运行时执行（需要 `adb root`）：

```bash
cat > /tmp/Vendor_0627_Product_0001.idc <<'EOF'
touch.deviceType = touchScreen
touch.orientationAware = 1
keyboard.layout = Generic
keyboard.characterMap = Generic
keyboard.orientationAware = 0
keyboard.builtIn = 1
cursor.mode = navigation
cursor.orientationAware = 1
EOF

adb root
adb shell mkdir -p /data/system/devices/idc
adb push /tmp/Vendor_0627_Product_0001.idc /data/system/devices/idc/
adb shell chown system:system /data/system/devices/idc/Vendor_0627_Product_0001.idc
adb shell chmod 644 /data/system/devices/idc/Vendor_0627_Product_0001.idc
adb shell 'stop; start'   # 让 InputReader 重新读配置，约 15 秒
```

文件名必须用**设备标识**（`Vendor_0627_Product_0001`），不能按设备名命名
（`qwerty2.idc` 会被 `/vendor/usr/idc` 压过）。副作用：Wipe Data 后要重做。

## License

MIT


## 开发检查

`python3 -m unittest discover -p 'test_*.py'` 检查补丁长度、部分映射、冲突映射和不支持的布局。这些合成数据检查不会修改 SDK 镜像，也不等同于模拟器冷启动验证。

## 写入与恢复的边界检查

参考 [rootAVD 的备份与恢复流程](https://github.com/newbit1/rootAVD)，补充以下保护，不引入其 root/Magisk 功能或代码：

- `--backup` 使用独占创建的文件名，连续执行不会覆盖旧备份。
- 写入前检查目标块完整、偏移在镜像内、原文与分析时一致；目录记录损坏、文件数据不足、inode 未使用 extent 时停止处理。
- 写后会检查整个目标块和 ext4 读回结果；可捕获的写入或校验失败会尝试还原并核验该块。断电、进程被强制终止和磁盘故障不能保证自动回滚，仍需完整备份。
- `--restore` 先在目标目录写入临时文件，再替换目标；复制失败不会先截断现有镜像。恢复时需要容纳一份完整临时镜像的可用空间。

测试会在临时目录生成一个小型 ext4 镜像，完整执行 dry-run、apply、重复补丁拒绝及 restore，并对整个文件逐字节比较；也覆盖损坏数据、校验失败回滚和恢复复制失败。不读取或修改本机 SDK。以上检查不等于真实 AVD 冷启动或 AVB 校验通过；操作真实镜像前请退出使用该镜像的模拟器。

### 元数据与分区范围

依据 [AOSP 的 LP 格式定义](https://android.googlesource.com/platform/system/core/+/refs/heads/main/fs_mgr/liblp/include/liblp/metadata_format.h)，解析时核对 LP header/tables 的 SHA-256、支持的版本、表项和 extent 索引及 block device 数据范围。GPT 表大小、分区范围和重名也会检查；ext4 读取被限制在选定 vendor 分区内，不能读取相邻分区作为文件内容。表数据设置 64 MiB 上限，超出时拒绝处理。

损坏或不支持的主元数据会停止处理，不自动尝试备用槽位。此脚本不是通用 GPT/LP 修复器，不验证全部 GPT CRC、几何副本或每个文件系统特性，也不支持活动快照/槽位标记的 vendor 分区。合成元数据测试只覆盖声明支持的解析路径和拒绝条件，实际系统镜像仍需先备份、dry-run 并冷启动验证。
