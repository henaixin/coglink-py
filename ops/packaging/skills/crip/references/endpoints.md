# CRIP 平台端点快照

- 抓取日期：2026-11-17
- 来源：平台 `/mc/install_app_config` + 前端分片
- 规模：23 个子应用、178 条前端路由、360 个后端接口

## 子应用（23）

所有子应用挂在 `/app/<name>/` 下：

```
/app/mc/
/app/portal/
/app/home/
/app/vam/
/app/am/
/app/cb/
/app/usm/
/app/um/
/app/acm/
/app/slsv2/
/app/urp/
/app/pm/
/app/gq/
/app/cpm/
/app/fl/
/app/sso/
/app/audit/
/app/ops/
/app/report/
/app/msg/
/app/file/
/app/dw/
/app/bi/
```

## 主要网关前缀（12，共 360 条接口中的 408 次命中按前缀归并）

| 前缀 | 接口数 |
| --- | ---: |
| `/vam` | 76 |
| `/am` | 55 |
| `/cb` | 47 |
| `/usm` | 46 |
| `/um` | 30 |
| `/acm` | 28 |
| `/slsv2` | 21 |
| `/urp` | 20 |
| `/pm` | 19 |
| `/gq` | 18 |
| `/cpm` | 15 |
| `/fl` | 13 |

## 示例路由（5）

| 路由 | 说明 |
| --- | --- |
| `/app/vam/device/list` | 设备列表 |
| `/app/um/user/list` | 用户列表 |
| `/app/pm/role/auth` | 角色授权 |
| `/app/acm/menu/config` | 菜单配置 |
| `/app/usm/session/online` | 在线会话 |

## 示例接口（5）

| 方法 | 路径 |
| --- | --- |
| GET | `/vam/api/device/page` |
| GET | `/am/api/app/list` |
| GET | `/cb/api/dashboard/summary` |
| GET | `/usm/api/session/online` |
| GET | `/pm/api/role/list` |

## 声明

这是**快照**，平台升级后会过期。需要最新清单时用 `crip_scan` 重新生成，不要拿本文件的数字当实时结论。
