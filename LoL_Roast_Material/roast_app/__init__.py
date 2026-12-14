# -*- coding: utf-8 -*-
"""酷評解説用ハイライト素材アプリ（モンタージュとは別アプリ）。

モンタージュ側（../LoL_AutoCine）の core / montage_studio は
読み取り import のみで再利用する。モンタージュ側のファイルは
このアプリからは一切変更しない。
"""
import sys
from pathlib import Path

# LoL_AutoCine/ を import パスへ（core.* / montage_studio.* 用）。
_AUTOCINE = Path(__file__).resolve().parent.parent.parent / "LoL_AutoCine"
if _AUTOCINE.is_dir() and str(_AUTOCINE) not in sys.path:
    sys.path.insert(0, str(_AUTOCINE))
