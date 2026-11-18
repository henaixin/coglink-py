# 平台路径清单

- 站点: `http://172.19.11.152:8081`
- 账号: `admin`
- 子应用: 23 个
- 前端路由: 178 条
- 后端接口: 360 条

## ai_warehouse_management (9)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/ai_warehouse_management`](http://172.19.11.152:8081/app/ai_warehouse_management/) |  | app-base |
| [`/ai-warehouse-management/algo-detail#/algo_manage_detail/:id`](http://172.19.11.152:8081/app/ai_warehouse_management/#/algo_manage_detail/:id) | 算法管理 | menu |
| [`/ai-warehouse-management/algo-detail/:page*`](http://172.19.11.152:8081/app/main-app/ai-warehouse-management/algo-detail/:page*) | 算法管理 | route |
| [`/ai-warehouse-management/algo-group#/algo_manage_group`](http://172.19.11.152:8081/app/ai_warehouse_management/#/algo_manage_group) | 算法管理 | menu |
| [`/ai-warehouse-management/algo-group/:page*`](http://172.19.11.152:8081/app/main-app/ai-warehouse-management/algo-group/:page*) | 算法管理 | route |
| [`/ai-warehouse-management/algo-manage#/algo_manage`](http://172.19.11.152:8081/app/ai_warehouse_management/#/algo_manage) | 算法管理 | menu |
| [`/ai-warehouse-management/algo-manage/:page*`](http://172.19.11.152:8081/app/main-app/ai-warehouse-management/algo-manage/:page*) | 算法管理 | route |
| [`/demo`](http://172.19.11.152:8081/app/main-app/demo) |  | route |
| [`/login`](http://172.19.11.152:8081/app/main-app/login) |  | route |

## algo_base_library (3)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/algo_base_library`](http://172.19.11.152:8081/app/algo_base_library/) |  | app-base |
| [`/dispatch/dispatch_algo_base_library#/algo_base_library`](http://172.19.11.152:8081/app/algo_base_library/#/algo_base_library) | 算法底库 | menu |
| [`/dispatch/dispatch_algo_base_library/:page*`](http://172.19.11.152:8081/app/main-app/dispatch/dispatch_algo_base_library/:page*) | 算法底库 | route |

## algo_info (6)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/algo_info`](http://172.19.11.152:8081/app/algo_info/) |  | app-base |
| [`/algorithm-dispatch/pre-scheduling/algorithm-list`](http://172.19.11.152:8081/app/main-app/algorithm-dispatch/pre-scheduling/algorithm-list) |  | redirect |
| [`/dispatch/pre-processing/algo-info#/algorithm-dispatch/pre-scheduling/algorithm-list`](http://172.19.11.152:8081/app/algo_info/#/algorithm-dispatch/pre-scheduling/algorithm-list) | 算法列表 | menu |
| [`/dispatch/pre-processing/algo-info-detail#/algorithm-dispatch/pre-scheduling/algorithm-list-detail`](http://172.19.11.152:8081/app/algo_info/#/algorithm-dispatch/pre-scheduling/algorithm-list-detail) | 算法列表 | menu |
| [`/dispatch/pre-processing/algo-info-detail/:page*`](http://172.19.11.152:8081/app/main-app/dispatch/pre-processing/algo-info-detail/:page*) | 算法列表 | route |
| [`/dispatch/pre-processing/algo-info/:page*`](http://172.19.11.152:8081/app/main-app/dispatch/pre-processing/algo-info/:page*) | 算法列表 | route |

## algo_log (6)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/algo_log`](http://172.19.11.152:8081/app/algo_log/) |  | app-base |
| [`/alarm-center/output-result/algorithm-log`](http://172.19.11.152:8081/app/main-app/alarm-center/output-result/algorithm-log) |  | redirect |
| [`/data/inference-output/algo#/alarm-center/output-result/algorithm-log`](http://172.19.11.152:8081/app/algo_log/#/alarm-center/output-result/algorithm-log) | 算法日志 | menu |
| [`/data/inference-output/algo/:page*`](http://172.19.11.152:8081/app/main-app/data/inference-output/algo/:page*) | 算法日志 | route |
| [`/data/inference-output/event#/alarm-center/output-result/event-log`](http://172.19.11.152:8081/app/algo_log/#/alarm-center/output-result/event-log) | 事件日志 | menu |
| [`/data/inference-output/event/:page*`](http://172.19.11.152:8081/app/main-app/data/inference-output/event/:page*) | 事件日志 | route |

## algo_log_sls_v2 (5)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/algo_log_sls_v2`](http://172.19.11.152:8081/app/algo_log_sls_v2/) |  | app-base |
| [`/data/inference-output/algo-sls#/alarm-center/output-result/algorithm-log-sls`](http://172.19.11.152:8081/app/algo_log_sls_v2/#/alarm-center/output-result/algorithm-log-sls) | 级联下级算法日志 | menu |
| [`/data/inference-output/algo-sls/:page*`](http://172.19.11.152:8081/app/main-app/data/inference-output/algo-sls/:page*) | 级联下级算法日志 | route |
| [`/data/inference-output/event-sls#/alarm-center/output-result/event-log-sls`](http://172.19.11.152:8081/app/algo_log_sls_v2/#/alarm-center/output-result/event-log-sls) | 级联下级事件日志 | menu |
| [`/data/inference-output/event-sls/:page*`](http://172.19.11.152:8081/app/main-app/data/inference-output/event-sls/:page*) | 级联下级事件日志 | route |

## algo_params_tool (5)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/algo_params_tool`](http://172.19.11.152:8081/app/algo_params_tool/) |  | app-base |
| [`/algo-params-tool#/detail/:datasetId`](http://172.19.11.152:8081/app/algo_params_tool/#/detail/:datasetId) | 调参工具 | menu |
| [`/algo-params-tool#/list`](http://172.19.11.152:8081/app/algo_params_tool/#/list) | 调参工具 | menu |
| [`/algo-params-tool/:page*`](http://172.19.11.152:8081/app/main-app/algo-params-tool/:page*) | 调参工具 | route |
| [`/list`](http://172.19.11.152:8081/app/main-app/list) |  | redirect |

## algo_store (11)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/algo_store`](http://172.19.11.152:8081/app/algo_store/) |  | app-base |
| [`/algorithm-store`](http://172.19.11.152:8081/app/main-app/algorithm-store) |  | redirect |
| [`/platform/store/algo-store#/algorithm-store`](http://172.19.11.152:8081/app/algo_store/#/algorithm-store) | 离线仓库 | menu |
| [`/platform/store/algo-store/:page*`](http://172.19.11.152:8081/app/main-app/platform/store/algo-store/:page*) | 离线仓库 | route |
| [`/platform/store/installed#/installed`](http://172.19.11.152:8081/app/algo_store/#/installed) | 已安装 | menu |
| [`/platform/store/installed#/installed/update-log`](http://172.19.11.152:8081/app/algo_store/#/installed/update-log) | 已安装 | menu |
| [`/platform/store/installed/:page*`](http://172.19.11.152:8081/app/main-app/platform/store/installed/:page*) | 已安装 | route |
| [`/platform/store/online-store#/online-store`](http://172.19.11.152:8081/app/algo_store/#/online-store) | 在线仓库 | menu |
| [`/platform/store/online-store-detail#/online-store/:id`](http://172.19.11.152:8081/app/algo_store/#/online-store/:id) | 在线仓库 | menu |
| [`/platform/store/online-store-detail/:page*`](http://172.19.11.152:8081/app/main-app/platform/store/online-store-detail/:page*) | 在线仓库 | route |
| [`/platform/store/online-store/:page*`](http://172.19.11.152:8081/app/main-app/platform/store/online-store/:page*) | 在线仓库 | route |

## blueprint_center (6)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/blueprint_center`](http://172.19.11.152:8081/app/blueprint_center/) |  | app-base |
| [`/app`](http://172.19.11.152:8081/app/main-app/app) |  | redirect |
| [`/blueprint-center/app#/app`](http://172.19.11.152:8081/app/blueprint_center/#/app) | 蓝图编排中心 | menu |
| [`/blueprint-center/app-dev#/app-dev`](http://172.19.11.152:8081/app/blueprint_center/#/app-dev) | 蓝图编排中心 | menu |
| [`/blueprint-center/app-workflow#/app-workflow/:id`](http://172.19.11.152:8081/app/blueprint_center/#/app-workflow/:id) | 蓝图编排中心 | menu |
| [`/blueprint-center/app:page*`](http://172.19.11.152:8081/app/main-app/blueprint-center/app:page*) | 蓝图编排中心 | route |

## cascade_v2 (11)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/cascade_v2`](http://172.19.11.152:8081/app/cascade_v2/) |  | app-base |
| [`/cascade/lower_detail_v2#/lower_detail_v2/:id`](http://172.19.11.152:8081/app/cascade_v2/#/lower_detail_v2/:id) | 下级管理(v2) | menu |
| [`/cascade/lower_detail_v2/:page*`](http://172.19.11.152:8081/app/main-app/cascade/lower_detail_v2/:page*) | 下级管理(v2) | route |
| [`/cascade/lower_v2#/lower_v2`](http://172.19.11.152:8081/app/cascade_v2/#/lower_v2) | 下级管理(v2) | menu |
| [`/cascade/lower_v2/:page*`](http://172.19.11.152:8081/app/main-app/cascade/lower_v2/:page*) | 下级管理(v2) | route |
| [`/cascade/network_v2#/network_v2`](http://172.19.11.152:8081/app/cascade_v2/#/network_v2) | 级联组网(v2) | menu |
| [`/cascade/network_v2/:page*`](http://172.19.11.152:8081/app/main-app/cascade/network_v2/:page*) | 级联组网(v2) | route |
| [`/cascade/superior_v2#/superior_v2`](http://172.19.11.152:8081/app/cascade_v2/#/superior_v2) | 上级管理(v2) | menu |
| [`/cascade/superior_v2/:page*`](http://172.19.11.152:8081/app/main-app/cascade/superior_v2/:page*) | 上级管理(v2) | route |
| [`/network_v2`](http://172.19.11.152:8081/app/main-app/network_v2) |  | route |
| [`/plugin-download`](http://172.19.11.152:8081/app/main-app/plugin-download) |  | route |

## cockpit (6)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/cockpit`](http://172.19.11.152:8081/app/cockpit/) |  | app-base |
| [`/cockpit-home`](http://172.19.11.152:8081/app/main-app/cockpit-home) |  | redirect |
| [`/cockpit/frame#/cockpit-frame`](http://172.19.11.152:8081/app/cockpit/#/cockpit-frame) | 数据看板 | menu |
| [`/cockpit/frame/:page*`](http://172.19.11.152:8081/app/main-app/cockpit/frame/:page*) | 数据看板 | route |
| [`/cockpit/home#/cockpit-home`](http://172.19.11.152:8081/app/cockpit/#/cockpit-home) | 数据看板 | menu |
| [`/cockpit/home/:page*`](http://172.19.11.152:8081/app/main-app/cockpit/home/:page*) | 数据看板 | route |

## executive_service (4)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/executive_service`](http://172.19.11.152:8081/app/executive_service/) |  | app-base |
| [`/dispatch/task/execute-service#/execute-service`](http://172.19.11.152:8081/app/executive_service/#/execute-service) | 分析服务状态 | menu |
| [`/dispatch/task/execute-service/:page*`](http://172.19.11.152:8081/app/main-app/dispatch/task/execute-service/:page*) | 分析服务状态 | route |
| [`/execute-service`](http://172.19.11.152:8081/app/main-app/execute-service) |  | redirect |

## face (4)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/face`](http://172.19.11.152:8081/app/face/) |  | app-base |
| [`/dispatch/dispatch_face#/face`](http://172.19.11.152:8081/app/face/#/face) | 人员库 | menu |
| [`/dispatch/dispatch_face/:page*`](http://172.19.11.152:8081/app/main-app/dispatch/dispatch_face/:page*) | 人员库 | route |
| [`/face`](http://172.19.11.152:8081/app/main-app/face) |  | redirect |

## image_analysis (3)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/image_analysis`](http://172.19.11.152:8081/app/image_analysis/) |  | app-base |
| [`/dispatch/task/img-analysis#/algorithm-dispatch/schedule-tasks/picture-analysis`](http://172.19.11.152:8081/app/image_analysis/#/algorithm-dispatch/schedule-tasks/picture-analysis) | 图片分析 | menu |
| [`/dispatch/task/img-analysis/:page*`](http://172.19.11.152:8081/app/main-app/dispatch/task/img-analysis/:page*) | 图片分析 | route |

## license_plate_database (4)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/license_plate_database`](http://172.19.11.152:8081/app/license_plate_database/) |  | app-base |
| [`/dispatch/dispatch_license_plate#/license_plate`](http://172.19.11.152:8081/app/license_plate_database/#/license_plate) | 车牌底库 | menu |
| [`/dispatch/dispatch_license_plate/:page*`](http://172.19.11.152:8081/app/main-app/dispatch/dispatch_license_plate/:page*) | 车牌底库 | route |
| [`/license_plate`](http://172.19.11.152:8081/app/main-app/license_plate) |  | redirect |

## main-app (28)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/403`](http://172.19.11.152:8081/app/main-app/403) |  | route |
| [`/404`](http://172.19.11.152:8081/app/main-app/404) |  | route |
| [`/advance-setting-def`](http://172.19.11.152:8081/app/main-app/advance-setting-def) |  | route |
| [`/advance-setting-def#/advance-setting`](http://172.19.11.152:8081/app/main-app/#/advance-setting) |  | fullPath |
| [`/advance-setting-def/:page*`](http://172.19.11.152:8081/app/main-app/advance-setting-def/:page*) |  | route |
| [`/app/child_cli`](http://172.19.11.152:8081/app/child_cli) |  | route |
| [`/app/menu_setting`](http://172.19.11.152:8081/app/menu_setting) |  | route |
| [`/auth`](http://172.19.11.152:8081/app/main-app/auth) |  | route |
| [`/data/child-cli/ant#/ant`](http://172.19.11.152:8081/app/main-app/#/ant) |  | fullPath |
| [`/data/child-cli/ant:page*`](http://172.19.11.152:8081/app/main-app/data/child-cli/ant:page*) |  | route |
| [`/data/child-cli/tailwind#/tailwind`](http://172.19.11.152:8081/app/main-app/#/tailwind) |  | fullPath |
| [`/data/inter-message`](http://172.19.11.152:8081/app/main-app/data/inter-message) |  | fullPath |
| [`/frame`](http://172.19.11.152:8081/app/main-app/frame) |  | route |
| [`/home`](http://172.19.11.152:8081/app/main-app/home) |  | route |
| [`/menu-setting-def`](http://172.19.11.152:8081/app/main-app/menu-setting-def) |  | route |
| [`/menu-setting-def#/menu-setting`](http://172.19.11.152:8081/app/main-app/#/menu-setting) |  | fullPath |
| [`/menu-setting-def/:page*`](http://172.19.11.152:8081/app/main-app/menu-setting-def/:page*) |  | route |
| [`/platform/menu-setting/menu-setting/:page*`](http://172.19.11.152:8081/app/main-app/platform/menu-setting/menu-setting/:page*) | 菜单设置 | route |
| [`/redirect`](http://172.19.11.152:8081/app/main-app/redirect) |  | route |
| [`/root`](http://172.19.11.152:8081/app/main-app/root) |  | route |
| [`/setting`](http://172.19.11.152:8081/app/main-app/setting) |  | route |
| [`/stream-test`](http://172.19.11.152:8081/app/main-app/stream-test) |  | route |
| [`/test`](http://172.19.11.152:8081/app/main-app/test) |  | route |
| [`/theme`](http://172.19.11.152:8081/app/main-app/theme) |  | route |
| [`/user`](http://172.19.11.152:8081/app/main-app/user) |  | route |
| [`account`](http://172.19.11.152:8081/app/main-appaccount) |  | route |
| [`edit-pwd`](http://172.19.11.152:8081/app/main-appedit-pwd) |  | route |
| [`login`](http://172.19.11.152:8081/app/main-applogin) |  | route |

## menu_setting (2)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/menu-setting`](http://172.19.11.152:8081/app/main-app/menu-setting) |  | redirect |
| [`/platform/menu-setting/menu-setting#/menu-setting`](http://172.19.11.152:8081/app/menu_setting/#/menu-setting) | 菜单设置 | menu |

## modal_voice (3)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/modal_voice`](http://172.19.11.152:8081/app/modal_voice/) |  | app-base |
| [`/dispatch/result-push/modal-voice#/modal-voice`](http://172.19.11.152:8081/app/modal_voice/#/modal-voice) | 报警弹窗及语音 | menu |
| [`/dispatch/result-push/modal-voice/:page*`](http://172.19.11.152:8081/app/main-app/dispatch/result-push/modal-voice/:page*) | 报警弹窗及语音 | route |

## open_center (10)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/open_center`](http://172.19.11.152:8081/app/open_center/) |  | app-base |
| [`/extended-application`](http://172.19.11.152:8081/app/main-app/extended-application) |  | redirect |
| [`/open-center/api-docs#/api-docs`](http://172.19.11.152:8081/app/open_center/#/api-docs) | 接口文档 | menu |
| [`/open-center/api-docs/:page*`](http://172.19.11.152:8081/app/main-app/open-center/api-docs/:page*) | 接口文档 | route |
| [`/open-center/extended-application#/extended-application`](http://172.19.11.152:8081/app/open_center/#/extended-application) | 接口授权 | menu |
| [`/open-center/extended-application/:page*`](http://172.19.11.152:8081/app/main-app/open-center/extended-application/:page*) | 接口授权 | route |
| [`/open-center/object-storage#/object_storage`](http://172.19.11.152:8081/app/open_center/#/object_storage) | 对象存储 | menu |
| [`/open-center/object-storage/:page*`](http://172.19.11.152:8081/app/main-app/open-center/object-storage/:page*) | 对象存储 | route |
| [`/open-center/password-free-login#/password_free_login`](http://172.19.11.152:8081/app/open_center/#/password_free_login) | 免密登录 | menu |
| [`/open-center/password-free-login/:page*`](http://172.19.11.152:8081/app/main-app/open-center/password-free-login/:page*) | 免密登录 | route |

## pil (4)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/pil`](http://172.19.11.152:8081/app/pil/) |  | app-base |
| [`/data/personnel_identification_log#/personnel_identification_log`](http://172.19.11.152:8081/app/pil/#/personnel_identification_log) | 人员识别日志 | menu |
| [`/data/personnel_identification_log/:page*`](http://172.19.11.152:8081/app/main-app/data/personnel_identification_log/:page*) | 人员识别日志 | route |
| [`/data/stranger_identification_log#/stranger_identification_log`](http://172.19.11.152:8081/app/pil/#/stranger_identification_log) | 陌生人识别日志 | menu |

## push_callback (11)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/push_callback`](http://172.19.11.152:8081/app/push_callback/) |  | app-base |
| [`/data/event-push-log#/event-push-log`](http://172.19.11.152:8081/app/push_callback/#/event-push-log) | 事件推送日志 | menu |
| [`/data/event-push-log/:page*`](http://172.19.11.152:8081/app/main-app/data/event-push-log/:page*) | 事件推送日志 | route |
| [`/data/inference-output/callback#/open-ability/alarm-push/push-log`](http://172.19.11.152:8081/app/push_callback/#/open-ability/alarm-push/push-log) | 算法推送日志 | menu |
| [`/data/inference-output/callback/:page*`](http://172.19.11.152:8081/app/main-app/data/inference-output/callback/:page*) | 算法推送日志 | route |
| [`/data/process-push-log#/process-push-log`](http://172.19.11.152:8081/app/push_callback/#/process-push-log) | 过程推送日志 | menu |
| [`/data/process-push-log/:page*`](http://172.19.11.152:8081/app/main-app/data/process-push-log/:page*) | 过程推送日志 | route |
| [`/data/result-push-log#/result-push-log`](http://172.19.11.152:8081/app/push_callback/#/result-push-log) | 结果推送日志 | menu |
| [`/data/result-push-log/:page*`](http://172.19.11.152:8081/app/main-app/data/result-push-log/:page*) | 结果推送日志 | route |
| [`/dispatch/result-push/callback#/open-ability/alarm-push/callback-output`](http://172.19.11.152:8081/app/push_callback/#/open-ability/alarm-push/callback-output) | 结果推送配置 | menu |
| [`/dispatch/result-push/callback/:page*`](http://172.19.11.152:8081/app/main-app/dispatch/result-push/callback/:page*) | 结果推送配置 | route |

## system_setting (9)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/system_setting`](http://172.19.11.152:8081/app/system_setting/) |  | app-base |
| [`/platform/system/audit#/audit`](http://172.19.11.152:8081/app/system_setting/#/audit) | 安全审计 | menu |
| [`/platform/system/audit/:page*`](http://172.19.11.152:8081/app/main-app/platform/system/audit/:page*) | 安全审计 | route |
| [`/platform/system/base-info#/base-info`](http://172.19.11.152:8081/app/system_setting/#/base-info) | 基础信息 | menu |
| [`/platform/system/base-info/:page*`](http://172.19.11.152:8081/app/main-app/platform/system/base-info/:page*) | 基础信息 | route |
| [`/platform/system/network#/network-config`](http://172.19.11.152:8081/app/system_setting/#/network-config) | 网络配置 | menu |
| [`/platform/system/network/:page*`](http://172.19.11.152:8081/app/main-app/platform/system/network/:page*) | 网络配置 | route |
| [`/platform/system/theme#/theme`](http://172.19.11.152:8081/app/system_setting/#/theme) | 系统主题 | menu |
| [`/platform/system/theme/:page*`](http://172.19.11.152:8081/app/main-app/platform/system/theme/:page*) | 系统主题 | route |

## universal_video_input (5)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/universal_video_input`](http://172.19.11.152:8081/app/universal_video_input/) |  | app-base |
| [`/dispatch/media-input/video-input#/basic-services/device-service/monitor-point`](http://172.19.11.152:8081/app/universal_video_input/#/basic-services/device-service/monitor-point) | 通用视频输入 | menu |
| [`/dispatch/media-input/video-input/:page*`](http://172.19.11.152:8081/app/main-app/dispatch/media-input/video-input/:page*) | 通用视频输入 | route |
| [`/video-file-management#/video-file-management`](http://172.19.11.152:8081/app/universal_video_input/#/video-file-management) | 视频文件管理 | menu |
| [`/video-file-management/:page*`](http://172.19.11.152:8081/app/main-app/video-file-management/:page*) | 视频文件管理 | route |

## user_permission (17)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/user_permission`](http://172.19.11.152:8081/app/user_permission/) |  | app-base |
| [`/platform/user-permission/system-permission#/system-permission`](http://172.19.11.152:8081/app/user_permission/#/system-permission) | 系统权限 | menu |
| [`/platform/user-permission/system-permission-create#/system-permission-create`](http://172.19.11.152:8081/app/user_permission/#/system-permission-create) | 系统权限 | menu |
| [`/platform/user-permission/system-permission-create/:page*`](http://172.19.11.152:8081/app/main-app/platform/user-permission/system-permission-create/:page*) | 系统权限 | route |
| [`/platform/user-permission/system-permission-detail#/system-permission-detail`](http://172.19.11.152:8081/app/user_permission/#/system-permission-detail) | 系统权限 | menu |
| [`/platform/user-permission/system-permission-detail/:page*`](http://172.19.11.152:8081/app/main-app/platform/user-permission/system-permission-detail/:page*) | 系统权限 | route |
| [`/platform/user-permission/system-permission-edit#/system-permission-edit`](http://172.19.11.152:8081/app/user_permission/#/system-permission-edit) | 系统权限 | menu |
| [`/platform/user-permission/system-permission-edit/:page*`](http://172.19.11.152:8081/app/main-app/platform/user-permission/system-permission-edit/:page*) | 系统权限 | route |
| [`/platform/user-permission/system-permission/:page*`](http://172.19.11.152:8081/app/main-app/platform/user-permission/system-permission/:page*) | 系统权限 | route |
| [`/platform/user-permission/user#/user`](http://172.19.11.152:8081/app/user_permission/#/user) | 用户管理 | menu |
| [`/platform/user-permission/user-detail#/user-detail/:id`](http://172.19.11.152:8081/app/user_permission/#/user-detail/:id) | 用户管理 | menu |
| [`/platform/user-permission/user-detail/:page*`](http://172.19.11.152:8081/app/main-app/platform/user-permission/user-detail/:page*) | 用户管理 | route |
| [`/platform/user-permission/user-group#/user-group`](http://172.19.11.152:8081/app/user_permission/#/user-group) | 用户组管理 | menu |
| [`/platform/user-permission/user-group-detail#/user-group-detail/:id`](http://172.19.11.152:8081/app/user_permission/#/user-group-detail/:id) | 用户组管理 | menu |
| [`/platform/user-permission/user-group-detail/:page*`](http://172.19.11.152:8081/app/main-app/platform/user-permission/user-group-detail/:page*) | 用户组管理 | route |
| [`/platform/user-permission/user-group/:page*`](http://172.19.11.152:8081/app/main-app/platform/user-permission/user-group/:page*) | 用户组管理 | route |
| [`/platform/user-permission/user/:page*`](http://172.19.11.152:8081/app/main-app/platform/user-permission/user/:page*) | 用户管理 | route |

## video_analysis (6)

| 路径 | 标题 | 类型 |
| --- | --- | --- |
| [`/app/video_analysis`](http://172.19.11.152:8081/app/video_analysis/) |  | app-base |
| [`/algorithm-dispatch/schedule-tasks/video-stream-analysis`](http://172.19.11.152:8081/app/main-app/algorithm-dispatch/schedule-tasks/video-stream-analysis) |  | redirect |
| [`/dispatch/task/video-analysis#/algorithm-dispatch/schedule-tasks/video-stream-analysis`](http://172.19.11.152:8081/app/video_analysis/#/algorithm-dispatch/schedule-tasks/video-stream-analysis) | 视频流分析 | menu |
| [`/dispatch/task/video-analysis/:page*`](http://172.19.11.152:8081/app/main-app/dispatch/task/video-analysis/:page*) | 视频流分析 | route |
| [`/task/video-file-analysis#/video-file-analysis`](http://172.19.11.152:8081/app/video_analysis/#/video-file-analysis) | 视频文件分析 | menu |
| [`/task/video-file-analysis/:page*`](http://172.19.11.152:8081/app/main-app/task/video-file-analysis/:page*) | 视频文件分析 | route |

## 平台菜单（已部署）

- 应用中心 (`appCenter`)
  - 蓝图编2.0 (`blueprint-center-menu`)
    - 蓝图编排中心 (`blueprint-center`)
  - 数据看板 (`cockpit`)
  - 智能分析 (`dispatchCenter`)
    - 媒体与输入 (`dispatchMediaInput`)
      - 摄像头配置 (`dispatch_universal_video_input`)
      - 视频文件管理 (`video_file_management`)
    - 算法配置 (`dispatchPreProcessing`)
      - 算法列表 (`dispatch_pre_process_algo_info`)
      - 人员库 (`dispatch_face`)
      - 算法底库 (`dispatch_algo_base_library`)
      - 车牌底库 (`dispatch_license_plate`)
    - 智能分析配置 (`dispatchTask`)
      - 视频流分析 (`dispatch_task_video_analysis`)
      - 图片分析 (`dispatch_task_img_analysis`)
      - 视频文件分析 (`video_file_analysis`)
      - 分析服务状态 (`dispatch_pre_process_executive_service`)
    - 结果推送 (`dispatchResultPush`)
      - 结果推送配置 (`dispatch_result_push_callback`)
      - 报警弹窗及语音 (`dispatch_result_push_modal_voice`)
  - 数据中心 (`dataCenter`)
    - 推理输出结果 (`reasoningOutputResult`)
      - 事件日志 (`data_event_log`)
      - 算法日志 (`data_algo_log`)
      - 事件推送日志 (`data_event_push_log`)
      - 算法推送日志 (`data_call_back_log`)
    - 人员识别结果 (`rLOutputResult`)
      - 人员识别日志 (`personnel_identification_log`)
      - 陌生人识别日志 (`stranger_identification_log`)
  - 级联管理 (`cascadeApp`)
    - 级联管理(v2) (`cascade_app_v2`)
      - 级联组网(v2) (`cascade_organize_network_v2`)
      - 上级管理(v2) (`cascade_superior_manage_v2`)
      - 下级管理(v2) (`cascade_lower_manage_v2`)
  - 平台管理 (`platformManager`)
    - AI仓库 (`blueprintStore`)
      - 在线仓库 (`online_store`)
      - 离线仓库 (`platform_algo_store`)
      - 已安装 (`store_installed`)
    - 用户及权限 (`platformUser`)
      - 用户管理 (`platform_user`)
      - 用户组管理 (`platform_user_group`)
      - 系统权限 (`platform_system_permission`)
    - 系统设置 (`platformSystem`)
      - 基础信息 (`platform_system_base_info`)
      - 系统主题 (`platform_system_theme`)
      - 网络配置 (`platform_network_setting`)
    - 站内信 (`data_inter_message_app`)
      - 站内信 (`data_inter_message`)
    - 开放能力 (`openCenterApp`)
      - 接口授权 (`open_extended_application`)
      - 接口文档 (`open_api_docs`)
      - 免密登录 (`open_login_free`)

## 平台菜单模板结构（3 套预置模板）

### 蓝图系统-应用版

- 应用中心 (`appCenter`)
  - 数据看板 (`cockpit`)
  - 智能分析 (`dispatchCenter`)
    - 媒体与输入 (`dispatchMediaInput`)
      - 摄像头配置 (`dispatch_universal_video_input`)
      - 视频文件管理 (`video_file_management`)
      - 国标流接入 (`dispatch_28181`)
      - GA/T 1400 (`dispatch_1400`)
      - 视频录像 (`dispatch_media_input_recording`)
      - 素材管理 (`dispatch_media_input_material`)
    - 算法配置 (`dispatchPreProcessing`)
      - 算法列表 (`dispatch_pre_process_algo_info`)
      - 算法增强 (`dispatch_pre_process_algo_enhancement`)
      - 3D算法标定 (`dispatch_pre_process_3d_calibration`)
      - 人员库 (`dispatch_face`)
      - 算法底库 (`dispatch_algo_base_library`)
      - 车牌底库 (`dispatch_license_plate`)
    - 智能分析配置 (`dispatchTask`)
      - 视频流分析 (`dispatch_task_video_analysis`)
      - 图片分析 (`dispatch_task_img_analysis`)
      - 视频文件分析 (`video_file_analysis`)
      - 分析服务状态 (`dispatch_pre_process_executive_service`)
    - 结果推送 (`dispatchResultPush`)
      - 结果推送配置 (`dispatch_result_push_callback`)
      - APP推送 (`dispatch_result_push_app`)
      - 邮件推送 (`dispatch_result_push_email`)
      - 报警弹窗及语音 (`dispatch_result_push_modal_voice`)
      - 对象存储 (`dispatch_result_push_object_storage`)
  - 数据中心 (`dataCenter`)
    - 推理输出结果 (`reasoningOutputResult`)
      - 事件日志 (`data_event_log`)
      - 算法日志 (`data_algo_log`)
      - 事件推送日志 (`data_event_push_log`)
      - 算法推送日志 (`data_call_back_log`)
    - 人员识别结果 (`rLOutputResult`)
      - 人员识别日志 (`personnel_identification_log`)
      - 陌生人识别日志 (`stranger_identification_log`)
  - 训练套件 (`ats_training_app`)
    - 数据集管理 (`ats_dataset_app`)
      - 数据集 (`ats_dataset_dataset`)
      - 标注任务 (`ats_dataset_annotation_task`)
    - 资源管理 (`ats_resource_app`)
      - 资源列表 (`ats_resource_list`)
      - 资源规格 (`ats_resource_standard`)
      - 集群配置 (`ats_cluster_config`)
    - 训练管理 (`ats_training_manager`)
      - 训练实例 (`ats_instance_list`)
      - 模型列表 (`ats_model_list`)
      - 镜像列表 (`ats_mirror_list`)
      - 模型转换 (`ats_model_conversion`)
      - 算法列表 (`ats_algorithm_list`)
  - 平台管理 (`platformManager`)
    - AI仓库 (`blueprintStore`)
      - 离线仓库 (`platform_algo_store`)
    - 用户及权限 (`platformUser`)
      - 用户管理 (`platform_user`)
      - 用户组管理 (`platform_user_group`)
      - 系统权限 (`platform_system_permission`)
    - 系统设置 (`platformSystem`)
      - 基础信息 (`platform_system_base_info`)
      - 系统主题 (`platform_system_theme`)
      - 网络配置 (`platform_network_setting`)
    - 站内信 (`data_inter_message_app`)
      - 站内信 (`data_inter_message`)
    - 开放能力 (`openCenterApp`)
      - 接口授权 (`open_extended_application`)
      - 接口文档 (`open_api_docs`)
      - 免密登录 (`open_login_free`)
      - 对象存储 (`open_object_storage`)
### 蓝图系统-级联边缘端

- 应用中心 (`appCenter`)
  - 数据看板 (`cockpit`)
  - 智能分析 (`dispatchCenter`)
    - 媒体与输入 (`dispatchMediaInput`)
      - 摄像头配置 (`dispatch_universal_video_input`)
      - 视频文件管理 (`video_file_management`)
      - 国标流接入 (`dispatch_28181`)
      - GA/T 1400 (`dispatch_1400`)
      - 视频录像 (`dispatch_media_input_recording`)
      - 素材管理 (`dispatch_media_input_material`)
    - 算法配置 (`dispatchPreProcessing`)
      - 算法列表 (`dispatch_pre_process_algo_info`)
      - 算法增强 (`dispatch_pre_process_algo_enhancement`)
      - 3D算法标定 (`dispatch_pre_process_3d_calibration`)
      - 人员库 (`dispatch_face`)
      - 算法底库 (`dispatch_algo_base_library`)
      - 车牌底库 (`dispatch_license_plate`)
    - 智能分析配置 (`dispatchTask`)
      - 视频流分析 (`dispatch_task_video_analysis`)
      - 图片分析 (`dispatch_task_img_analysis`)
      - 视频文件分析 (`video_file_analysis`)
      - 分析服务状态 (`dispatch_pre_process_executive_service`)
    - 结果推送 (`dispatchResultPush`)
      - 结果推送配置 (`dispatch_result_push_callback`)
      - APP推送 (`dispatch_result_push_app`)
      - 邮件推送 (`dispatch_result_push_email`)
      - 报警弹窗及语音 (`dispatch_result_push_modal_voice`)
      - 对象存储 (`dispatch_result_push_object_storage`)
  - 数据中心 (`dataCenter`)
    - 推理输出结果 (`reasoningOutputResult`)
      - 事件日志 (`data_event_log`)
      - 算法日志 (`data_algo_log`)
      - 事件推送日志 (`data_event_push_log`)
      - 算法推送日志 (`data_call_back_log`)
    - 人员识别结果 (`rLOutputResult`)
      - 人员识别日志 (`personnel_identification_log`)
      - 陌生人识别日志 (`stranger_identification_log`)
  - 级联管理 (`cascadeApp`)
    - 级联管理(v1) (`cascade_app_v1`)
      - 级联组网(v1) (`cascade_organize_network_v1`)
      - 上级管理(v1) (`cascade_superior_manage_v1`)
      - 下级管理(v1) (`cascade_lower_manage_v1`)
    - 级联管理(v2) (`cascade_app_v2`)
      - 级联组网(v2) (`cascade_organize_network_v2`)
      - 上级管理(v2) (`cascade_superior_manage_v2`)
      - 下级管理(v2) (`cascade_lower_manage_v2`)
  - 训练套件 (`ats_training_app`)
    - 数据集管理 (`ats_dataset_app`)
      - 数据集 (`ats_dataset_dataset`)
      - 标注任务 (`ats_dataset_annotation_task`)
    - 资源管理 (`ats_resource_app`)
      - 资源列表 (`ats_resource_list`)
      - 资源规格 (`ats_resource_standard`)
      - 集群配置 (`ats_cluster_config`)
    - 训练管理 (`ats_training_manager`)
      - 训练实例 (`ats_instance_list`)
      - 模型列表 (`ats_model_list`)
      - 镜像列表 (`ats_mirror_list`)
      - 模型转换 (`ats_model_conversion`)
      - 算法列表 (`ats_algorithm_list`)
  - 平台管理 (`platformManager`)
    - AI仓库 (`blueprintStore`)
      - 在线仓库 (`online_store`)
      - 离线仓库 (`platform_algo_store`)
      - 已安装 (`store_installed`)
    - 用户及权限 (`platformUser`)
      - 用户管理 (`platform_user`)
      - 用户组管理 (`platform_user_group`)
      - 系统权限 (`platform_system_permission`)
    - 系统设置 (`platformSystem`)
      - 基础信息 (`platform_system_base_info`)
      - 系统主题 (`platform_system_theme`)
      - 网络配置 (`platform_network_setting`)
    - 站内信 (`data_inter_message_app`)
      - 站内信 (`data_inter_message`)
    - 开放能力 (`openCenterApp`)
      - 接口授权 (`open_extended_application`)
      - 接口文档 (`open_api_docs`)
      - 免密登录 (`open_login_free`)
### 蓝图系统-级联中心端

- 应用中心 (`appCenter`)
  - 数据看板 (`cockpit`)
  - 智能分析 (`dispatchCenter`)
    - 媒体与输入 (`dispatchMediaInput`)
      - 摄像头配置 (`dispatch_universal_video_input`)
      - 视频文件管理 (`video_file_management`)
      - 国标流接入 (`dispatch_28181`)
      - GA/T 1400 (`dispatch_1400`)
      - 视频录像 (`dispatch_media_input_recording`)
      - 素材管理 (`dispatch_media_input_material`)
    - 算法配置 (`dispatchPreProcessing`)
      - 算法列表 (`dispatch_pre_process_algo_info`)
      - 算法增强 (`dispatch_pre_process_algo_enhancement`)
      - 3D算法标定 (`dispatch_pre_process_3d_calibration`)
      - 人员库 (`dispatch_face`)
      - 算法底库 (`dispatch_algo_base_library`)
      - 车牌底库 (`dispatch_license_plate`)
    - 智能分析配置 (`dispatchTask`)
      - 视频流分析 (`dispatch_task_video_analysis`)
      - 图片分析 (`dispatch_task_img_analysis`)
      - 视频文件分析 (`video_file_analysis`)
      - 分析服务状态 (`dispatch_pre_process_executive_service`)
    - 结果推送 (`dispatchResultPush`)
      - 结果推送配置 (`dispatch_result_push_callback`)
      - APP推送 (`dispatch_result_push_app`)
      - 邮件推送 (`dispatch_result_push_email`)
      - 报警弹窗及语音 (`dispatch_result_push_modal_voice`)
      - 对象存储 (`dispatch_result_push_object_storage`)
  - 数据中心 (`dataCenter`)
    - 推理输出结果 (`reasoningOutputResult`)
      - 事件日志 (`data_event_log`)
      - 算法日志 (`data_algo_log`)
      - 事件推送日志 (`data_event_push_log`)
      - 算法推送日志 (`data_call_back_log`)
    - 人员识别结果 (`rLOutputResult`)
      - 人员识别日志 (`personnel_identification_log`)
      - 陌生人识别日志 (`stranger_identification_log`)
  - 级联管理 (`cascadeApp`)
    - AI仓库管理 (`ai_warehouse_management_app`)
      - 算法管理 (`ai_warehouse_management_algo`)
      - 应用管理 (`ai_warehouse_management_application`)
    - 级联管理(v1) (`cascade_app_v1`)
      - 网络管理(v1) (`cascade_network_manage`)
      - 级联组网(v1) (`cascade_organize_network_v1`)
      - 上级管理(v1) (`cascade_superior_manage_v1`)
      - 下级管理(v1) (`cascade_lower_manage_v1`)
    - 级联管理(v2) (`cascade_app_v2`)
      - 网络管理(v2) (`cascade_network_manage_v2`)
      - 级联组网(v2) (`cascade_organize_network_v2`)
      - 上级管理(v2) (`cascade_superior_manage_v2`)
      - 下级管理(v2) (`cascade_lower_manage_v2`)
  - 训练套件 (`ats_training_app`)
    - 数据集管理 (`ats_dataset_app`)
      - 数据集 (`ats_dataset_dataset`)
      - 标注任务 (`ats_dataset_annotation_task`)
    - 资源管理 (`ats_resource_app`)
      - 资源列表 (`ats_resource_list`)
      - 资源规格 (`ats_resource_standard`)
      - 集群配置 (`ats_cluster_config`)
    - 训练管理 (`ats_training_manager`)
      - 训练实例 (`ats_instance_list`)
      - 模型列表 (`ats_model_list`)
      - 镜像列表 (`ats_mirror_list`)
      - 模型转换 (`ats_model_conversion`)
      - 算法列表 (`ats_algorithm_list`)
  - 平台管理 (`platformManager`)
    - AI仓库 (`blueprintStore`)
      - 在线仓库 (`online_store`)
      - 离线仓库 (`platform_algo_store`)
      - 已安装 (`store_installed`)
    - 用户及权限 (`platformUser`)
      - 用户管理 (`platform_user`)
      - 用户组管理 (`platform_user_group`)
      - 系统权限 (`platform_system_permission`)
    - 系统设置 (`platformSystem`)
      - 基础信息 (`platform_system_base_info`)
      - 系统主题 (`platform_system_theme`)
      - 网络配置 (`platform_network_setting`)
    - 站内信 (`data_inter_message_app`)
      - 站内信 (`data_inter_message`)
    - 开放能力 (`openCenterApp`)
      - 接口授权 (`open_extended_application`)
      - 接口文档 (`open_api_docs`)
      - 免密登录 (`open_login_free`)
