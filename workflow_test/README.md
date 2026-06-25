# Workflow Test 使用说明

这个目录是 Digi-Key 爬虫链路的最小工程化闭环，用来验证：

```text
目录任务 -> 下载分片 CSV -> 合并 CSV -> 下载图片 -> 回写本地图片路径
```

当前浏览器下载逻辑仍然复用已经调通的 demo：

```text
../digikey_ruyipage_download_demo.py
```

`workflow_test` 只负责任务调度、状态记录、CSV 合并、图片下载和结果整理。

## 文件说明

```text
download_worker.py  下载 worker，负责按目录任务下载 Digi-Key CSV 分片
merge_worker.py     合并 worker，负责把同一分类下的分片 CSV 合成 merged_*.csv
image_worker.py     图片 worker，负责下载图片并把本地图片路径写回 merged_*.csv
workflow_worker.py  公共实现和旧版聚合入口，三个 worker 目前复用这里的逻辑
workflow.sqlite3    本地任务数据库
output/             CSV、图片、日志等输出目录
```

## 数据库

数据库位置：

```text
workflow_test/workflow.sqlite3
```

目前包含两张表：

```text
categories  目录元数据，来自 digikey_deepest_categories_local_new.csv
tasks       下载、合并、图片三个阶段的任务状态
```

`categories.category_id` 使用三级目录名称，例如：

```text
互锁开关
安全继电器
机器安全 - 垫子
```

如果三级目录名称重复，会自动追加 Digi-Key 数字目录 ID，例如：

```text
配件__1234
```

Digi-Key URL 末尾的数字 ID 单独保存在：

```text
categories.digikey_category_id
```

## 初始化

首次创建或完全重置数据库：

```powershell
.\.venv\Scripts\python.exe .\workflow_test\workflow_worker.py init --reset
```

只刷新目录元数据，不清空已有任务状态：

```powershell
.\.venv\Scripts\python.exe .\workflow_test\workflow_worker.py init
```

查看当前任务状态：

```powershell
.\.venv\Scripts\python.exe .\workflow_test\workflow_worker.py status
```

## 下载 Worker

按目录 CSV 原始顺序下载 100 个分类：

```powershell
.\.venv\Scripts\python.exe .\workflow_test\download_worker.py --csv-order --limit 100
```

只跑目录前三个分类：

```powershell
.\.venv\Scripts\python.exe .\workflow_test\download_worker.py --first-n-csv 3 --limit 3
```

测试指定分类，并限制最多下载 2 个 CSV：

```powershell
.\.venv\Scripts\python.exe .\workflow_test\download_worker.py --category-id "互锁开关" --max-pages 2
```

只预览将要执行的下载命令，不真正启动浏览器：

```powershell
.\.venv\Scripts\python.exe .\workflow_test\download_worker.py --first-n-csv 3 --limit 3 --dry-run
```

如果上次运行中断，残留在 `running` 状态的下载任务会在下次启动时自动恢复为可重试任务。只有在你明确要并发运行多个下载 worker 时，才考虑关闭这个行为：

```powershell
.\.venv\Scripts\python.exe .\workflow_test\download_worker.py --no-recover-running
```

## 合并 Worker

合并已经下载完成的分类，并在合并成功后删除分片 CSV：

```powershell
.\.venv\Scripts\python.exe .\workflow_test\merge_worker.py --watch --delete-shards
```

只预览可合并任务，不实际写文件：

```powershell
.\.venv\Scripts\python.exe .\workflow_test\merge_worker.py --dry-run
```

合并后的文件名示例：

```text
merged_1060.csv
```

合并 worker 会在每一行后面追加目录字段：

```text
所属一级目录
所属二级目录
所属三级目录
所属目录路径
所属目录ID
DigiKey目录ID
```

## 图片 Worker

图片 worker 默认处理已经合并完成的分类，读取 `merged_*.csv` 中的 `图片` 字段，下载图片到本地：

```powershell
.\.venv\Scripts\python.exe .\workflow_test\image_worker.py --watch
```

只预览将要下载的图片，不真正访问网络：

```powershell
.\.venv\Scripts\python.exe .\workflow_test\image_worker.py --dry-run
```

测试阶段如果还没合并，也可以直接从分片 CSV 读取图片字段：

```powershell
.\.venv\Scripts\python.exe .\workflow_test\image_worker.py --from-shards --max-images 10
```

图片命名规则：

```text
优先使用 制造商零件编号
如果为空，回退使用 DK 零件编号
```

图片保存位置：

```text
workflow_test/output/<一级目录>/<二级目录>/<三级目录>/images/
```

图片下载成功后，worker 会把本地图片路径写回 `merged_*.csv` 的字段：

```text
本地文件地址
```

如果想改字段名：

```powershell
.\.venv\Scripts\python.exe .\workflow_test\image_worker.py --local-path-column "本地图片地址"
```

## 推荐运行方式

三个终端并行运行：

```powershell
# 终端 1：下载
.\.venv\Scripts\python.exe .\workflow_test\download_worker.py --csv-order --limit 100

# 终端 2：合并
.\.venv\Scripts\python.exe .\workflow_test\merge_worker.py --watch --delete-shards

# 终端 3：图片
.\.venv\Scripts\python.exe .\workflow_test\image_worker.py --watch
```

注意：目前下载 worker 不建议并发开多个。合并 worker 和图片 worker 可以和下载 worker 并行，因为它们只处理已经完成的任务。

## 输出结构

输出目录按目录层级保存：

```text
workflow_test/output/<一级目录名>/<二级目录名>/<元件>/
```

示例：

```text
workflow_test/output/安全产品/机器安全/互锁开关/
  merged_1060.csv
  progress_1060.json
  worker.log
  images/
  downloads/
```

## 当前适用范围

当前 workflow 适合小批量到中批量工程试跑。建议先跑前三个目录或几十个目录，确认：

```text
下载状态正常
合并文件存在
分片 CSV 被删除
merged CSV 包含所属目录字段
图片保存到 images/
merged CSV 包含本地文件地址字段
```

再扩大到全目录运行。
