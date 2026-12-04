# -*- coding: utf-8 -*-
"""一次性清洗 data/*.json 里的 HTML 实体。

来源：采集上游 txt/网页时没做 unescape，URL 里出现 `&amp;`。
播放器把 `&amp;playlive=1` 原样发给网关，参数名变成 `amp;playlive`，
鉴权参数 `amp;authid` 认不出来 —— 网关返回 200 但 body 是空的，用户看到黑屏转圈。
实测订阅里 126 条属于这类。

清洗范围：字符串值 + dict key（url_state / url_lat 都用 URL 当 key）。
"""
import glob
import json
import os
import shutil
import time

REP = [("&amp;", "&"), ("&#38;", "&"), ("&#x26;", "&"),
       ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'")]


def clean(x):
    if isinstance(x, str):
        if "&" not in x:
            return x
        for a, b in REP:
            if a in x:
                x = x.replace(a, b)
        return x
    if isinstance(x, list):
        return [clean(i) for i in x]
    if isinstance(x, dict):
        return {clean(k): clean(v) for k, v in x.items()}
    return x


def main():
    bak = "backup/jsons-" + time.strftime("%H%M")
    os.makedirs(bak, exist_ok=True)
    total = 0
    for f in sorted(glob.glob("data/*.json")):
        try:
            raw = open(f, encoding="utf-8").read()
            d = json.loads(raw)
        except Exception:
            continue
        if "&amp;" not in raw and "&lt;" not in raw and "&#" not in raw:
            continue
        shutil.copy2(f, bak)
        n = raw.count("&amp;")
        json.dump(clean(d), open(f, "w", encoding="utf-8"), ensure_ascii=False)
        print("  %-26s 清洗 %d 处" % (os.path.basename(f), n))
        total += n
    print("合计 %d 处，备份在 %s" % (total, bak))


if __name__ == "__main__":
    main()
