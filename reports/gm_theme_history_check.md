# 掘金概念成分时点核验 · 2026-12-13

**判定：当前可访问的概念接口不能作为 hype_watch 三段历史回测的数据源。** 不生成历史 themes.csv，不以行业或当前名单回填。此判定限于本次 SDK、终端和账户，不涵盖另行采购的数据服务。

[东财掘金查询文档](https://emquant.18.cn/help/doc/python/python_select_api.html)区分板块成分与指数历史成分。[板块分类](https://emt.18.cn/api/quant-help/data/stock.html)中概念类别为 1003。检查本机 gm 3.0.191 和临时解包的 [3.0.193](https://pypi.org/project/gm/3.0.193/)，公开函数 stk_get_sector_constituents 仅接收 sector_code。传入 date、trade_date、start_date 均报 TypeError。

## 实测

本机版本查询分类返回 1010。临时版公开接口在 protobuf 转换时报 FieldDescriptor.label 错误，因此用临时版自带的请求和响应类型直接读取同一数据服务的返回值。没有修改系统安装。请求有 date 字段，响应只有板块代码、名称、股票代码及简称。

对 2015-01-05、2020-01-02、2025-01-02、2026-10-20、空日期及 invalid 分别查询。每个板块六次排序后代码列表指纹一致。下表指纹为 MD5 前十位，仅作集合比较。

| 板块 | 每次返回数 | 指纹 | 本地证券表匹配数 | 其中晚于 2015-01-05 上市 |
|---|---:|---|---:|---:|
| 007500 液冷服务器 | 186 | 6319fdd307 | 174 | 99 |
| 007503 混合现实 | 34 | 6167268e78 | 30 | 18 |

例如 2015 年的液冷名单含 2025-11-18 上市的 301638。反向查询 SZSE.300750、SHSE.600519、SZSE.002837 所属概念，四个有效日期及空日期均为 103 条，排序后指纹 c395ac19b8。另试指数历史接口，007500 和对照 SHSE.000300 均返回 1028，此路径未能验证，不据此推断其他权限的覆盖范围。

## 复核方法

项目根目录，已连接终端、GM_TOKEN 在环境中、隔离解释器使用 gm 3.0.193，设置 PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python。以下为只读诊断，使用非公开字段，不作为生产适配器。最新名单会变化，复核重点为同轮不同日期是否一致、是否包含未上市标的。

```python
import hashlib, os
import pandas as pd
import gm.api as gm
from gm.api import ds_fund as d

gm.set_token(os.environ["GM_TOKEN"])
inst = pd.read_parquet("data/processed_2025_2026/instruments.parquet")
for code in ("007500", "007503"):
    for day in ("2015-01-05", "2020-01-02", "2025-01-02", "2026-10-20", "", "invalid"):
        req = d.GetSectorConstituentsReq(sector_code=code, date=day)
        rc, raw = d.py_gmi_stk_get_sector_constituents(req.SerializeToString())
        if rc:
            raise RuntimeError(rc)
        ids = sorted(x.symbol for x in d.GetSectorConstituentsRsp.FromString(raw).data)
        print(code, day, len(ids), hashlib.md5(str(ids).encode()).hexdigest()[:10])
        if day == "2015-01-05":
            match = inst[inst.symbol.isin([x[-6:] for x in ids])]
            print(len(match), (pd.to_datetime(match.list_date) > day).sum())
```

撤回条件为取得可验证的历史快照或成分加入、退出和可知日期，覆盖各段交易日及历史已消失的题材，通过已知调入调出事件和未上市股票核验。只剔除未来上市股票仍会保留后来加入题材的老股票，不能消除前视。
