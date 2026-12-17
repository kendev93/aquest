"""维护与构建脚本包。

把 ``scripts`` 声明为常规包后，``aquest init-db`` 和 PyInstaller 构建都能通过
``scripts.init_postgres_runtime`` 稳定导入；直接执行 ``python scripts/xxx.py``
时 ``__package__`` 为空，脚本内部仍走同目录导入分支。
"""
