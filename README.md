# CrispASR 转写工作室 (crispasr-studio.py)

 在 crispasr 音频转写功能基础上, 实现"边转写边听边改"的一体化流程:

 ## 主要功能
   1. 后台逐段流式转写: 调用 crispasr.exe, 用 --flush-after 1 让 SRT 每段实时刷到
      stdout, 主线程边解析边把"带时间戳的分段"追加到表格, 无需等整段完成。
   2. 边转边播放: 内置 QtMultimedia 播放器, 音频加载后即可随时播放/暂停/拖动,
      与转写线程互不阻塞。
   3. 实时修正文本: 表格"文本"列可直接编辑, 改动即时记录, 可导出修订后的
      SRT / TXT / JSON。
   4. 点击语句自动播放对应音频: 单击(或双击)任一分段行, 播放器跳转到该段起始时间
      并播放到段尾自动暂停; 可勾选"循环本段"反复听改。进度播放时自动高亮当前句。


## 环境需求
 为满足win7需求，使用python3.8+PyQt5(含 QtMultimedia 模块）编写
 win7下安装 Python 3.8.x + PyQt5==5.15.2 
 高版本python PyQt5应该也可以正常运行。
  
## 使用方法
 crispasr程序放到脚本同目录下，或者放到系统 path 环境变量目录中
  1. 添加音频
  2. 输入想用的模型，建议放到脚本目录下。国内建议用<https://hf-mirror.com/>，优先选择cstr下面的模型
  3. 选择语言，加速方式、线程等信息
  4. 选择VAD模型，可以直接输入模型的全名，也建议放到脚本目录。同样建议<https://hf-mirror.com/>
  5. 开始转写。
  6. 转写过程中会读取命令行输出中的信息，显示 在右侧。双相关文本可以修改，可以一边听、一边转、一边校正。
  7. 校正完成后，可行选择导出相关文本。
  8. 也可以导出之前导出的srt文件进行校对   
<img width="1280" height="720" alt="crispasr-studio" src="https://github.com/user-attachments/assets/e85223c6-a5e8-4f05-8f02-e15c09f50367" />

