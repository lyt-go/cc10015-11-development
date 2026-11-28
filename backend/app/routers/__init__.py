# -*- coding: utf-8 -*-
"""业务路由汇总：专用领域路由先注册，通用资源路由兜底动态模块路径。"""
from __future__ import annotations

from app.routers import resource, station_approach

# station_approach 含 /api/station-approach 固定前缀，必须排在通用
# /api/{module} 动态路由之前，否则固定路径会被抢先匹配。
ROUTERS = [station_approach, resource]
