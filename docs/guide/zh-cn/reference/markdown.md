---
description: 介绍 Specivo 在工作项描述、评论和维基页面中支持的 Markdown 语法，包括文本格式、代码块、图表、@提及和 [[维基链接]]。
---

# 文本格式 {#text-formatting}

在 Specivo 中，凡是需要写较长文字的地方都支持 **Markdown**：工作项（Issue）描述、评论和维基（Wiki）页面。三处的语法完全相同。本页说明支持哪些语法，以及 Specivo 特有的两项扩展：`@username` 提及和 `[[wiki links]]`。

## 标题 {#headings}

```markdown
# Heading 1
## Heading 2
### Heading 3
```

在维基中，页面标题已经作为页面的大标题显示，所以正文请从 `##` 开始，不要再写一个 `#` 一级标题。

## 强调 {#emphasis}

| Markdown | 效果 |
|---|---|
| `**bold**` | **bold** |
| `*italic*` | *italic* |
| `***bold italic***` | ***bold italic*** |
| `` `inline code` `` | `inline code` |

## 列表 {#lists}

```markdown
- First item
- Second item
  - Nested item

1. Step one
2. Step two
```

也支持任务列表：

```markdown
- [x] Done
- [ ] Not done yet
```

## 链接和图片 {#links-and-images}

```markdown
[Link text](https://specivo.example.com)
![Alt text](https://specivo.example.com/image.png)
```

直接写出的网址（例如 `https://specivo.example.com/docs`）会自动变成链接，不必为了让网址可以点击而使用 `[text](url)` 写法。

要在工作项或维基页面中附加并嵌入图片，先把图片作为[附件](../issues/attachments.md)上传，再链接到它。

存放在其他网站上的图片只显示为指向该图片的链接，除非管理员允许显示来自该网站的图片。这样可以避免读者的数据流向其他网站，详见[外部图片](../install/external-images.md)。

## 引用 {#blockquotes}

```markdown
> A quoted line.
> Continues the same quote.
```

## 表格 {#tables}

```markdown
| Field    | Type   | Required |
|----------|--------|----------|
| subject  | string | yes      |
| due date | date   | no       |
```

管道符表格会渲染为带样式的表格，适合用来列出字段和选项对照表。

## 代码块 {#code-blocks}

用三个反引号围住代码，并加上语言标识以启用语法高亮：

````markdown
```python
def hello(name: str) -> str:
    return f"Hello, {name}"
```
````

语言标识（`python`、`bash`、`json`、`yaml`、`sql` 等）决定高亮配色。

## 图表 {#diagrams}

语言标识为 `mermaid` 的代码块会按 [Mermaid](https://mermaid.js.org/) 语法绘制成图表：流程图、时序图、类图、状态图、甘特图、饼图等。

````markdown
```mermaid
flowchart LR
    New --> InProgress[In progress] --> Review --> Done
    Review -->|changes requested| InProgress
```
````

图表在工作项描述、评论、维基页面和编辑器预览中都可以使用，而且不需要访问互联网。标签是纯文本：标签中的 HTML 按原样显示，`click` 链接和回调不起作用。如果图表有语法错误，则显示一条简短提示，并在提示下方以代码块形式显示图表源码。搜索和导出处理的是图表的源码文本。图表比页面宽时，在宽屏上会缩小到适合页面的宽度；在手机上则保持原始尺寸，可以左右滑动查看。

## @username 提及 {#username-mentions}

输入 `@` 加用户名即可提及某人。提及会链接到对方的个人资料，并 **通知对方**：

```markdown
@alex can you review this before the release?
```

提及可用于工作项描述和评论。需要把某个人拉进讨论时就用它。

## 工作项引用 {#issue-references}

在描述、评论或维基页面中写下工作项编号（例如 `ACME-123`），Specivo 会把它转成指向该工作项的链接。不需要任何特殊语法，直接写编号即可。

**只有工作项确实存在时**，Specivo 才会把引用转成链接（工作项被[移动](../issues/updating.md#move-an-issue-to-another-project)前曾经存在也算，这时旧编号仍然有效）。看起来像编号、却对应不上真实工作项的字符串，例如 `API-2` 这样的版本号、零件编号或打错的编号，会保留为纯文本，不会变成死链。这样引用才值得信任：只要是链接，另一端就一定有一个真实的工作项。

你无权查看的工作项也是如此。如果编号指向私有工作项，或者指向因角色权限而对你不可见的工作项，你看到的就是纯文本而不是链接，因此引用不会泄露该工作项的存在。代码（代码块或 `` `inline code` ``）和原始 HTML 块中的编号按原样保留。

## 维基交叉链接 {#wiki-cross-links}

在维基中，用双方括号链接到同一项目中的其他页面：

```markdown
See [[Release Process]] for the steps.
```

可以按标题链接（`[[Release Process]]`），也可以按 slug 链接（`[[release-process]]`）。slug 会被规范化，所以 `[[My Page]]`、`[[my-page]]` 和 `[[My_Page]]` 都指向同一个页面。代码（代码块或 `` `inline code` ``）和原始 HTML 块中的双方括号按原样显示，不会变成链接。

链接到其他项目的维基页面时，在前面加上项目标识：`[[OPS:Runbook]]` 或 `[[OPS:Runbook|the runbook]]`。如果冒号前面的部分不是项目标识，整段文字就被当作当前维基中的页面名称（`[[Q3: Plans]]`）。以纯文本形式写的引用 `wiki:OPS/runbook` 同样会链接到该页面。更多内容见[链接与历史记录](../wiki/history-linking.md#link-to-another-projects-wiki)。

## 长度和复杂度限制 {#size-and-complexity-limits}

描述、评论、维基页面，以及版本或重复任务的描述，最多可容纳 **262,144 个字符**（256 Ki）。超出长度的文本无法保存，系统会提示该上限；请把内容拆分到多个页面或多条评论中。编辑器预览的上限相同。已经存储的超限文本（例如导入的内容）会保留下来，并以纯文本显示。

格式化耗时过长的文本会 **以纯文本显示**，上方附一条简短提示，内容不会有任何删减。普通文档不会遇到这种情况，即使包含几千个链接也一样。这项限制针对的是这样的文本：几千个未闭合的 `[` 或 `<`、同一个标题重复几千次，或者列表和引用嵌套超过 50 层。修改文本后，它就会恢复正常渲染。

!!! tip "保持简单"
    只使用上面列出的元素。Specivo 渲染的是标准 Markdown 加上本页介绍的两项扩展，没有在这里列出的写法，不要想当然地认为它能渲染。
