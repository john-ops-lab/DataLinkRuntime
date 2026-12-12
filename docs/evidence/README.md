# 验证记录

这里保留规格直接引用的验收摘要、复现材料和设计参考。版本发布与合并结果见 [Releases](https://github.com/john-ops-lab/DataLinkRuntime/releases) 和 [CI](https://github.com/john-ops-lab/DataLinkRuntime/actions/workflows/ci.yml)。

- [托管输入](../../openspec/changes/issue127-unified-input-object/tasks.md)按阶段记录文件生命周期、故障恢复、迁移和回滚。原始矩阵里列出的截图名描述测试当时的输出，不随源码分发。
- [AI 附件](issue202-multimodal-attachments/acceptance.md)和[收尾验证](issue202-multimodal-attachments/closeout-20261022.md)说明测试样本、失败和适用范围。
- [AI 助手设计与测试](../testing/issue215-ai-assistant.md)保留设计参考和合成输入样例。

运行浏览器测试前，优先把脚本提供的输出目录指向仓库外的私有位置。发布复现说明时使用合成输入、相对路径及脱敏摘要。原始截图、浏览器报告、日志和部署配置留在本地。
