<p align="center">
  <img src="static/logo.svg" width="84" height="84" alt="ComicBox logo">
</p>

<h1 align="center">漫匣 ComicBox</h1>

<p align="center">面向中文用户的自托管漫画阅读服务 · Docker 一键部署 · 明亮 / 暗黑双主题</p>

---

## 这个项目是什么

把 NAS、软路由或家用服务器上的漫画目录变成可浏览、可阅读、可续读的私人书库。

## 功能

- **格式全覆盖**：CBZ/ZIP、CBR/RAR（含 RAR5）、CB7/7Z、CBT/TAR.TAR.GZ、PDF、EPUB、纯图片目录、单张图片。
- **命名规则继承**：`Vol.1` / `第1卷` / `v01` / `第1话` / `Ch.001` / `#001` / `S01` / `Season 01` / `番外 SP02` / 韩文 `12화` / 俄文 `Том 1` 等。
- **目录组织兼容**：系列目录、卷目录嵌套、话目录、平铺根目录、图片章节、Special 目录、兼容 ComicInfo.xml。
- **完整 Web UI**：首页总览、书库筛选与搜索、系列详情、章节列表、续读卡片、书库管理与路径浏览、设置页。
- **阅读器**：默认条漫模式，单页 / 双页 / 条漫三个独立图标 + 页面适配按钮；双击画面 2 倍放大 / 还原；左右阅读方向切换，键盘、点击热区、滑动、页码滑杆，进度自动保存；模式切换即时写回设置页；「继续阅读」定位上次页，「从头阅读」重置进度。
- **网络漫画**：内置离线演示源，并提供自定义 HTML 规则源体系（URL 模板 + 正则），可适配任意第三方站点完成搜索、章节浏览与在线阅读，图片经后端代理缓存。
- **主题**：明亮 / 暗黑 / 跟随系统，使用 View Transitions 圆形扩散动画，不支持时自动降级为颜色渐变。
- **移动端长按治理**：全局屏蔽长按系统菜单、文本选中、图片保存与拖拽，保留滚动与点击；阅读器长按用于切换工具栏，业务扩展入口为 `window.MBLongPress.on(el, fn)`。
- **响应式**：桌面侧边栏、平板收起图标栏、手机底部标签栏，卡片网格自适应。
- **松耦合架构**：格式解析、命名规则、路径访问、扫描入库、查询服务彼此独立，新增格式或数据源不改核心。
- **标准化路径接口**：所有文件访问经 `PathProvider`，已为 WebDAV / SMB / 对象存储预留实现位。
- **部署零依赖**：单容器，内置 bsdtar 处理 RAR，数据全部落在 `/data`。

## 快速开始

### 一键脚本（推荐，服务器上执行）

```bash
# 在项目目录内
bash install.sh -p 你的访问密码 -d /path/to/comic -w /path/to/photo -P 7788
```

脚本会检测并安装 Docker、生成 compose、构建镜像并启动，最后打印访问地址与密码。

| 参数 | 说明 | 默认值 |
|---|---|---|
| `-p` | 访问密码（不填则随机生成并打印） | 随机 |
| `-P` | Web 端口 | `7788` |
| `-d` | 宿主机漫画目录（挂载到 `/comic`，可读写以支持网络源下载） | `./comic` |
| `-w` | 宿主机写真目录（挂载到 `/photo`） | `./photo` |
| `-c` | 数据目录（索引、封面、进度、设置） | `./data` |
| `-n` | 容器名称 | `comicbox` |
| `-i` | 使用已构建镜像，跳过本地构建 | 空 |
| `-t` | 时区 | `Asia/Shanghai` |

### docker compose

新建 `compose.yaml`（或 `docker-compose.yml`），使用已发布镜像：

```yaml
services:
  comicbox:
    image: ikimi/comicbox:latest
    container_name: comicbox
    restart: unless-stopped
    ports:
      - 7788:7788
    environment:
      TZ: Asia/Shanghai
      COMIC_PASSWORD: 改成你的访问密码
      COMIC_DATA: /data
      COMIC_ROOTS: /comic:/photo
    volumes:
      - ./data:/data
      - ./comic:/comic
      - ./photo:/photo
      # 可选：挂载自定义网络源规则
      # - ./rules:/app/rules:ro
    logging:
      driver: json-file
      options:
        max-size: 10m
        max-file: 3
```

```bash
docker compose pull
docker compose up -d
```

如果要从源码构建，把 `image:` 换成 `build: .`，然后执行 `docker compose up -d --build`。

启动后访问 `http://服务器IP:7788`，进入「书库管理」添加 `/comic` 并扫描（漫画），
再添加 `/photo` 并把类型选为「写真」。

### docker run

```bash
docker run -d --name comicbox --restart unless-stopped \
  -p 7788:7788 \
  -e TZ=Asia/Shanghai \
  -e COMIC_PASSWORD=你的访问密码 \
  -e COMIC_ROOTS=/comic:/photo \
  -v ./data:/data \
  -v /volume1/comic:/comic \
  -v /volume1/photo:/photo \
  ikimi/comicbox:latest
```

### 升级 / 卸载

```bash
docker compose up -d --build     # 重新构建升级，./data 保留
bash uninstall.sh -y             # 停止并删除容器，数据默认保留
bash uninstall.sh -y -d -i       # 连数据目录与镜像一起清理
```

## 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `COMIC_PASSWORD` | 空 | 访问密码；留空则免登录，公网部署请务必设置 |
| `COMIC_PORT` | `7788` | 容器内监听端口 |
| `COMIC_DATA` | `/data` | 数据目录（SQLite、封面缓存、会话、设置） |
| `COMIC_ROOTS` | `/comic:/photo` | 允许浏览的根目录，Linux 下用 `:` 分隔；新增书库时只能从这些根目录进入 |
| `COMIC_TITLE` | `漫匣 ComicBox` | 站点标题 |
| `COMIC_SESSION_DAYS` | `30` | “记住登录”有效天数 |
| `COMIC_NET_INFO_TTL` | `21600` | 网络源详情 / 章节目录缓存秒数（默认 6 小时）；详情页右上角刷新按钮可强制重取 |
| `COMIC_NET_HTML_TTL` | `180` | 网络源页面级缓存秒数：详情页与章节页是同一 URL 时只下载一次 |
| `COMIC_NET_RULES_TTL` | `8` | 规则文件扫描缓存秒数；规则改动后最多 8 秒生效 |

数据目录结构：

```
data/
├── comicbox.db     # 书库 / 系列 / 单行本 / 阅读进度索引
├── settings.json   # 界面与阅读偏好、排除目录
├── sessions.json   # 登录会话
├── covers/         # 系列封面缓存
├── thumbs/         # 单行本缩略图
└── cache/          # 预留的页面缓存
```

## 格式支持矩阵

| 类别 | 扩展名 | 说明 |
|---|---|---|
| 压缩包 | `.cbz` `.zip` | 标准 zip，兼容 Windows / macOS 打包（自动忽略 `__MACOSX`、`._` 文件） |
| 压缩包 | `.cbr` `.rar` | 通过 libarchive(bsdtar) 读取，支持 RAR4 / RAR5 |
| 压缩包 | `.cb7` `.7z` `.7zip` | 通过 py7zr 读取 |
| 压缩包 | `.cbt` `.tar` `.tar.gz` `.tgz` | 标准 tar |
| 电子书 | `.pdf` | 服务端逐页渲染为图片，支持 `?w=` 指定宽度 |
| 电子书 | `.epub` | 按 spine 顺序提取图片页；纯文本 epub 会退化为图片清单 |
| 图片 | `.jpg` `.jpeg` `.png` `.webp` `.gif` `.avif` `.bmp` | 目录即一章；包内按自然排序 |

## 命名与目录规则

### 目录 → 系列 → 单行本

| 目录结构 | 解析结果 |
|---|---|
| `library/海贼王/第01话.cbz` | 系列「海贼王」，第 1 话 |
| `library/进击的巨人/Vol.01/`（图片） | 系列「进击的巨人」，第 1 卷（图片目录为一章） |
| `library/进击的巨人/Vol.02/第05话.cbz` | 系列「进击的巨人」，第 2 卷文件夹下的第 5 话 |
| `library/火影忍者 001.cbz`<br>`library/火影忍者 002.cbz` | 根目录平铺时按文件名分组，系列「火影忍者」 |
| `library/图片系列/第01话/*.jpg` | 系列「图片系列」，第 1 话 |
| `library/Specials/SP01.cbz` | 识别为特别篇，独立排序在最后 |
| `library/某书.pdf` | 书籍库中作为单本，按 PDF 页数阅读 |

- 以 `.` 开头的目录 / 文件、`@eaDir`、`__MACOSX`、`#recycle` 等系统目录自动跳过（可在设置里追加排除）。
- 系列封面优先级：`info.json` 的 `cover` → 系列目录中的 `cover.*` / `folder.*` / `poster.*` / `封面.*` → 第一本书第一页。
- 若压缩包内或目录内存在 `ComicInfo.xml`，会读取 Series / Volume / Number / Summary / Writer / Genre / Year 等字段，其中卷号、话号、简介、作者、分类、年份会覆盖文件名解析结果。系列名仍以目录名为准，避免英文元数据覆盖中文书名。

### 文件名解析示例（均为自动化测试用例）

| 文件名 | 系列 | 卷 | 话 |
|---|---|---|---|
| `海贼王 第1035话 路飞的梦想.cbz` | 海贼王 | — | 1035 |
| `[汉化组] 进击的巨人 第139话 [完].cbz` | 进击的巨人 | — | 139 |
| `火影忍者 v01 c001.zip` | 火影忍者 | 1 | 1 |
| `One Piece Vol.20 Ch.177.cbz` | One Piece | 20 | 177 |
| `死神 第10卷.cbz` | 死神 | 10 | — |
| `鬼灭之刃 卷12 第105话.cbr` | 鬼灭之刃 | 12 | 105 |
| `Tower Of God S01 014.cbz` | Tower Of God | 1 | 14 |
| `咒术回战 番外 SP02.cbz` | 咒术回战 番外 | — | 特别篇 |
| `테스트 12화.cbz` | 테스트 | 12 | 12 |

排序规则：有卷号的书按卷、话排序；无卷号（连载话）排在其后按话排序；特别篇最后。包内图片使用自然排序（`1.jpg < 2.jpg < 10.jpg`）。

### 信息编辑（info.json）

每个系列都有一份独立的 `info.json`，写入该系列的真实目录：

```
/photo/秀人网/info.json          ← 写真系列按工作室归组，写工作室目录
/comic/海贼王/info.json          ← 普通系列写系列目录
```

字段：`title` / `author` / `description` / `genre` / `tags` / `people` / `studio` / `date` / `status` / `published` / `source` / `comicId` / `cover` / `coverUrl` / `remark` / `extra`。

- `cover` 是相对 `info.json` 所在目录的文件名，可用 `../` 指向子目录里的图；写真工作室目录本身没有封面时，不填即自动取第一套图的第一页。
- 编辑入口：系列详情页「编辑信息」，或写真页对卡片右键 →「编辑信息」；弹窗顶部会显示本次写入的完整路径。
- 写真页右键 →「移除写真」只删除索引记录，不动磁盘文件，重新扫描也不会自动恢复；页面右上角「已移除」可随时还原。

## Web UI 与阅读器

- **首页**：问候语、统计、整体阅读完成度进度环、继续阅读横向卡片、最近添加、在读系列。
- **书库**：按书库 / 状态（全部、在读、未读、已读完）筛选，按名称、更新时间、添加时间、数量、阅读时间排序，支持分页加载与顶部全局搜索。
- **系列详情**：封面、作者、类型、年份、简介、继续阅读按钮、章节列表（卷 / 话 / 页数 / 进度）。
- **阅读器**：默认条漫（竖屏连续滚动），工具栏提供单页 / 双页 / 条漫三个独立图标和页面适配按钮，当前模式高亮；`←/→` 翻页，空格下一页，`1/2/3` 快速切换模式，`F` 全屏，`Esc` 退出；点击左右 30% 区域翻页，中间切换工具栏；手机可左右滑动。阅读进度自动上报，切换模式会同步更新设置页的默认模式。
- **网络漫画**：侧边栏 / 底部标签栏进入「网络漫画」，内置离线演示源，并支持自定义 HTML 规则源切换、搜索、章节列表与在线阅读；在线图片由后端代理并缓存，避免跨域与源站防盗链问题。
- **主题切换**：右上角按钮，圆形扩散过渡；设置页可在明亮 / 暗黑 / 跟随系统之间切换。

### 网络漫画（自定义规则源）

不依赖任何官方漫画服务。每个第三方源由一组「URL 模板 + 正则规则」描述，在「设置 → 网络漫画」的
JSON 编辑器中维护，保存后自动出现在「网络漫画」的源切换列表：

```json
[
  {
    "id": "example",
    "name": "示例站点",
    "baseUrl": "https://example.com",
    "searchPath": "/search?q={q}",
    "listPath": "/list",
    "listPattern": "<a class=\"item\" href=\"(?P<id>/comic/[0-9]+)\">\\s*<img src=\"(?P<cover>[^\"]+)\"><h3>(?P<title>[^<]+)</h3>",
    "detailPattern": "<h1>(?P<title>[^<]+)</h1>\\s*<p class=\"desc\">(?P<description>[^<]+)</p>",
    "chaptersPath": "{id}",
    "chapterPattern": "<a class=\"chapter\" href=\"(?P<id>/chapter/[^\"]+)\">(?P<name>[^<]+)</a>",
    "pagesPath": "{chapter}",
    "pagePattern": "<img class=\"page\" data-src=\"(?P<src>[^\"]+)\""
  }
]
```

| 字段 | 说明 |
|---|---|
| `id` / `name` / `baseUrl` | 必填，源标识、显示名与站点根地址 |
| `searchPath` / `listPath` | 搜索地址（`{q}` 关键词自动编码）/ 无关键词时的列表页 |
| `listPattern` | 列表项正则，命名分组 `id` `title` `cover`（`href` / `name` 为别名） |
| `detailPattern` | 详情页正则，分组 `title` `cover` `author` `description` `status`（可选） |
| `chaptersPath` | 章节页地址模板，默认 `{id}`（漫画详情页 URL） |
| `chapterPattern` | 章节项正则，分组 `id` `name`（`href` / `title` 为别名） |
| `pagesPath` | 阅读页地址模板，默认 `{chapter}`（章节 URL） |
| `pagePattern` | 图片地址正则，分组 `src`；缺省时自动提取页面中的图片链接 |
| `charset` / `headers` | 页面编码（默认自动识别）与附加请求头（如 Referer） |

下载默认保存到漫画目录（`/comic`，与写真目录区分），章节结构与本地书库一致，不需要先建书库。
每下完一章会在该目录写入 `.comicbox-downloads.json` 记录作品与章节，因此：

- 清空 `/data` 卷重新部署后，桌面端仍会把已落盘的章节识别为「已下载」，不会重复下载；
- 重新建立书库并扫描，已下载的作品会直接作为本地系列出现；
- 该文件是隐藏文件，扫描时自动忽略，可随时删除（删除后只是丢失「已下载」标记，不影响图片）。

实现位置：[network.py](app/network.py)：`NetworkSource` 定义统一接口，`RuleSource` 负责规则解析，
`list_sources()` / `get_source()` 按设置动态注册。规则源的章节页数在点击时由 `/api/network/pages`
按需解析，随后进入阅读器。

「网络源设置」把源分成「不需要代理」和「需要代理」两组，拖动卡片可调整组内顺序，也可把源拖进
「需要代理」框自动开启代理；「需要代理」模块右上角的「代理设置」会统一应用到该模块内所有源。
分组与顺序保存在 `settings.networkGroups`，并同步影响「网络漫画」页的源切换顺序。桌面端支持
拖拽，移动端长按卡片后可拖动排序/跨组拖放。

如需新增内置源，继承 `NetworkSource` 并实现 `search / detail / chapters / page` 即可，前端自动出现在源列表。

## 架构

```
app/
├── main.py       FastAPI 入口、静态资源、登录守卫、启动扫描
├── api.py        /api/* 路由（书库、系列、单行本、页面、进度、路径、设置、会话）
├── services.py   查询与媒体服务（列表、详情、封面、缩略图、页面字节、统计）
├── scanner.py    文件系统遍历 → 系列归属 → 增量入库（线程 + SQLite 事务）
├── naming.py     命名规则（卷 / 话 / 系列正则、自然排序、ComicInfo 解析）
├── formats.py    格式解析层（ZipSource / RarSource / SevenZipSource / TarSource / PdfSource / EpubSource / FolderSource）
├── network.py    网络漫画源（离线演示源 + 自定义 HTML 规则引擎）
├── sources.py    标准化路径访问接口（PathProvider + 注册表）
├── language.py   界面语言包（读取 language 文件夹的 JSON）
├── db.py         SQLite 表结构与连接管理（WAL）
├── config.py     环境变量与 settings.json
└── auth.py       可选口令登录与会话
static/           原生 HTML/CSS/JS Web UI（无构建步骤）
language/         界面语言包 zh-CN / zh-TW / zh-HK / en / ja / ko / ru / de / fr 各一个 JSON
```

### 路径访问扩展接口

业务代码不直接拼接文件路径，统一通过 `PathProvider`：

```python
from app.sources import PathProvider, registry

class WebDavProvider(PathProvider):
    scheme = "webdav"
    def resolve(self, path): ...
    def exists(self, path): ...
    def is_dir(self, path): ...
    def stat(self, path): ...
    def listdir(self, path): ...
    def open(self, path): ...

registry.register("webdav", lambda: WebDavProvider(...))
```

接入后，路径浏览、书库扫描、页面读取都可以只传虚拟路径（如 `webdav://comic/海贼王/第01话.cbz`），无需改动扫描器与阅读器。

### 新增漫画格式

```python
from app.formats import BookSource, _EXT_SOURCE

class MySource(BookSource):
    format = "mysrc"
    def _list(self): return [...]          # 返回按显示顺序排列的页面名
    def read(self, index, width=0): ...    # 返回图片字节（width 仅对可栅格化格式生效）

_EXT_SOURCE[".mysrc"] = MySource
```

封面生成、缩略图、阅读器、进度统计会自动生效。

## 界面多语言

和 `rules/` 一样，语言包是独立目录 `language/` 下的一组 JSON，随仓库发布；把同名文件放进
`data/language/` 可以覆盖或新增语言，刷新页面即生效（无需重启）。

```
language/
├── zh-CN.json   简体中文（主语言，也是翻译模板）
├── zh-TW.json   繁體中文（台灣）
├── zh-HK.json   繁體中文（香港）
├── en.json      English
├── ja.json      日本語
├── ko.json      한국어
├── ru.json      Русский
├── de.json      Deutsch
└── fr.json      Français
```

文件结构：

```json
{
  "code": "en",
  "label": "English",        // 语言下拉里显示的名字，用该语言自身书写
  "htmlLang": "en",          // 写到 <html lang>
  "order": 3,                // 排序，越小越靠前
  "strings": { "首页": "Home", "收藏": "Favorites" },
  "rules": [["^共 (.+) 个系列$", "$1 series"]]
}
```

- **键是简体中文原文**（也就是源码里写的文案），简体中文是内置默认语言：词表缺失时直接显示原文，
  所以 `zh-CN.json` 只是「全量键清单 / 翻译模板」，什么都不填也能正常显示中文。
- `rules` 处理带变量的句子：正则匹配 + `$1` 引用捕获组，适合「共 3 个系列」这类拼接文案。
- 新增语言：复制 `en.json` 改名（如 `es.json`），改 `code / label / htmlLang / order`，
  再翻译 `strings` 与 `rules` 即可，语言下拉会自动多出一项。

切换入口在「设置 → 外观 → 语言」，选择后写入本地 `localStorage` 与服务端 `settings.locale`（换设备保持一致），
然后整页重载渲染新语言。

切换时会自动把对应语言包复制一份到 `data/language/<code>.json`，方便直接改译文：只需要保留想改的词条，
其余键自动沿用内置版本（加载时是「内置为底 + 本地覆盖」的合并，不是整份替换）。删掉该文件即回到内置版本。

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/bootstrap` | 首页数据 + 书库 + 设置 + 可浏览根目录 |
| GET/POST | `/api/libraries` | 列出 / 新增书库（新增后自动扫描） |
| PATCH/DELETE | `/api/libraries/{id}` | 修改 / 删除书库；书库类型变更会清空该库索引并自动按新类型重扫 |
| POST/GET | `/api/libraries/{id}/scan` | 触发扫描 / 查询扫描进度 |
| GET | `/api/series` | 系列列表（`q` `library` `status` `sort` `page` `size`） |
| GET | `/api/series/{id}` | 系列详情与章节 |
| GET | `/api/series/{id}/cover?w=` | 系列封面 |
| GET | `/api/books/{id}` | 单行本详情 |
| GET | `/api/books/{id}/pages` | 页面数量与名称 |
| GET | `/api/books/{id}/pages/{n}?w=` | 页面图片（可缩放） |
| GET | `/api/books/{id}/thumb?w=` | 单行本缩略图 |
| PUT | `/api/books/{id}/progress` | 保存阅读进度 `{page}` |
| GET | `/api/paths/roots` `/api/paths/list?path=` | 目录浏览（受 `COMIC_ROOTS` 限制） |
| GET/PUT | `/api/settings` | 读取 / 保存偏好（含默认阅读模式、自定义网络源规则） |
| GET | `/api/network/sources` | 网络漫画源列表与配置状态 |
| GET | `/api/network/search?source=&q=` | 网络源搜索 |
| GET | `/api/network/detail?source=&id=` | 网络漫画详情与章节 |
| GET | `/api/network/page?source=&comic=&chapter=&order=&n=` | 在线章节页面（后端代理） |
| GET | `/api/network/pages?source=&comic=&chapter=` | 解析章节页数（规则源按需） |
| GET | `/api/network/cover?source=&id=|u=` | 网络漫画封面代理 |
| GET | `/api/network/test?source=` | 测试规则源可访问性与解析数量 |
| GET | `/api/languages` | 可用语言列表（`language/` 与 `data/language/` 中的 JSON） |
| GET | `/api/languages/{code}` | 单个语言包（`strings` + `rules`），前端一次性加载 |
| POST | `/api/languages/{code}/export` | 把内置语言包复制到 `data/language/` 便于修改（已存在则跳过） |

## 常见问题

**Q：添加书库时提示路径不在允许范围内？**
容器只允许浏览 `COMIC_ROOTS` 与已添加书库的路径。把目录挂载进容器并加入 `COMIC_ROOTS` 后重启即可。

**Q：RAR 读不出来？**
镜像内已安装 `libarchive-tools`（bsdtar）。若自行裁剪镜像，请确保存在 `bsdtar` 或 `tar`。

**Q：为什么有的章节排序不对？**
优先检查文件名中的卷 / 话标记是否规范；也可以在系列详情点击「重新扫描」。排序规则为：有卷号 → 卷、话；无卷号 → 话；特别篇最后。

**Q：扫描很慢？**
封面与页面是懒加载的，只有打开系列 / 阅读时才解码。首次扫描需要遍历目录并读取压缩包目录表；机械硬盘或大量 PDF 时建议避开高峰。

**Q：阅读进度保存在哪？**
SQLite `data/comicbox.db` 的 `progress` 表，按单行本记录页码与完成状态。删除数据目录会清空。

**Q：会修改我的漫画文件吗？**
不会。浏览、扫描与阅读只读取媒体目录；只有在使用「网络源下载」时，才会向所选漫画目录写入新下载的章节（因此该目录需可写，不能是只读挂载）。封面与缩略图缓存在 `/data` 下。

## 声明

本项目不提供任何漫画内容，仅作为本地文件管理与阅读工具。请确保你拥有所阅读内容的合法使用权。
