#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""예전 진입점 호환용 래퍼.

실제 파이프라인은 main.py 에 있다. `python run_docu.py --topic "..."` 처럼
예전 습관으로 실행해도 main.py 와 똑같이 동작하도록 넘겨 준다.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from main import main

if __name__ == "__main__":
    main()
