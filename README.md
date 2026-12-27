# U盘自适应分区工具

这是一个 Windows 绿色版（无需安装）U 盘分区工具源码，按以下原则工作：

- 默认是**保留模式**：只在 MBR 分区表中增加第二个分区记录。
- **清空并重建模式**：适用于普通 U 盘，删除原分区结构并建立前 10MB FAT12、后面全部空间 FAT32。
- 保留模式下，第一个分区、启动代码、磁盘签名和 MBR 其它字节保持不变。
- 写入前自动备份原始 512 字节 MBR，并在写入后回读验证。
- 如果后半段已有可识别文件系统，保留模式使用其对应的分区类型，不把它强行转换成 FAT32。
- 如果后半段未识别到文件系统，保留模式不会格式化，只会在用户明确确认后新增分区记录。
- 只有用户显式选择“格式化为 FAT32”、勾选确认并再次确认，才会写入新的 FAT32 元数据。
- 清空并重建模式会先备份原始 MBR 和原第一分区区域，然后回读验证新的 MBR、FAT12 和 FAT32 引导扇区。
- 保留模式拒绝自动处理已有第二至第四分区的磁盘，避免覆盖未知分区；清空重建模式会明确替换全部分区记录。
- 不支持 4Kn（4096 字节扇区）磁盘；当前版本只处理 512 字节扇区的 MBR 磁盘。

## 目录

- `usb_adaptive_partitioner.py`：Windows Tk GUI、物理磁盘读取和写入逻辑
- `partition_core.py`：MBR 解析、分区计算、序列化逻辑
- `fat12.py`：10MB 第一 FAT12 分区的布局和元数据生成
- `fat32.py`：FAT32 布局和启动元数据生成
- `tests/`：标准库 `unittest` 测试
- `.github/workflows/build.yml`：GitHub Actions 测试并打包 Windows EXE

## 在 Windows 上本地运行

需要 Python 3.11 或更新版本。以管理员身份打开命令提示符：

```bat
python usb_adaptive_partitioner.py
```

程序启动后：

1. 选择目标 `PhysicalDriveN`，不要凭盘符猜测磁盘。
2. 点击“检查”，确认编号和容量。
3. 默认使用“保留”模式。
4. 勾选确认框后才会启用写入按钮。
5. 写入后重新插拔 U 盘，再在磁盘管理或 DiskGenius 中检查。

普通 U 盘如果原来是一个占满全盘的大分区，应选择“清空并重建”，而不是先在 Windows 中格式化。该模式会删除 U 盘原有数据，自动创建：

```text
LBA 63       — 10MB FAT12 空分区
LBA 20480    — 剩余全部空间 FAT32 空分区
```

清空重建不会恢复 `启动区.pmf` 里的文件，只创建空白的 FAT12/FAT32 分区结构。如果需要原启动区中的 `BOOTMGR` 等文件，还需要单独恢复文件镜像。

## 运行测试

```bat
python -m unittest discover -s tests -v
```

## 打包 EXE

本项目已经提供 GitHub Actions。上传到 GitHub 后，打开：

`Actions → Build Windows EXE → Run workflow`

构建完成后，在该工作流的 Artifacts 中下载 `UsbAdaptivePartitioner-windows`。解压后直接运行 `UsbAdaptivePartitioner.exe`，不需要安装 Python。

也可以在 Windows 上本地打包：

```bat
python -m pip install pyinstaller
pyinstaller --noconfirm --clean --onefile --windowed --name UsbAdaptivePartitioner usb_adaptive_partitioner.py
```

EXE 位于 `dist\\UsbAdaptivePartitioner.exe`。

## 重要限制

现有三个 DiskGenius 文件只能证明原始备份中记录了一个 10MB 分区，不能证明 10MB 后面一定存在可恢复的文件系统。工具因此不会凭空猜测数据结构：

- 后半段检测到 FAT32/NTFS/exFAT/FAT12/FAT16 时，保留模式只补分区表记录。
- 后半段没有可识别文件系统时，新增分区记录后可能显示为 RAW；这不是格式化。
- FAT32 格式化选项会重建后半段的文件系统元数据，原有数据不能再按原文件系统使用；第一个分区不会写入。
- 清空并重建模式会删除现有分区表，并重建两个分区；必须先备份 U 盘中的全部重要数据。
- 当前清空重建创建的是空白 FAT12 第一分区，不会自动把 `启动区.pmf` 转换或恢复成其中的启动文件。
- 写入物理磁盘有真实风险。必须核对 `PhysicalDriveN`、容量和目标设备，不能在没有备份的情况下对系统盘操作。
