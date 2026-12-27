"""深度调研：对一家公司列清单、分项查找、用证据写初稿。

    skill.py     读 skills/research/ 里的清单模板和提示词；请模型按 JSON 回答
    plan.py      列清单、选文档
    evidence.py  把子 Agent 读过的原文整理成一条条证据，逐条和原文核对
    write.py     用证据写初稿
    nodes.py     上面几步做成图的节点
    graph.py     把节点连成图，从头或从断点运行
"""
