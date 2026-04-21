# dingExpress

快递信息查询及定时提醒。

## 安装

通过LangBot插件市场安装使用

通过webui配置`uapis`的请求APIKEY

## 用法

- `/ddex 快递单号`：首次查询并记录该单号
- `/ddex 快递单号 手机尾号`：当接口提示暂无物流信息时，带 4 位手机尾号重试
- `/ddex list`：查看当前会话记录的快递
- `/ddex check`：手动检查当前会话全部未签收快递
- `/ddex del 快递单号`：删除该单号提醒

开启 `enable_scheduled_reminders` 后，插件会按 `reminder_time` 每天查询一次所有未签收快递，并发送到首次记录该单号的私聊。物流信息命中内置签收关键词后，该单号会自动停止后续检查。

## API 供应商

默认使用 `providers/uapis.json`，请求地址为：

`https://uapis.cn/api/v1/misc/tracking/query`

## 问题反馈及功能开发

[![QQ群](https://img.shields.io/badge/QQ群-965312424-green)](https://qm.qq.com/cgi-bin/qm/qr?k=en97YqjfYaLpebd9Nn8gbSvxVrGdIXy2&jump_from=webapi&authKey=41BmkEjbGeJ81jJNdv7Bf5EDlmW8EHZeH7/nktkXYdLGpZ3ISOS7Ur4MKWXC7xIx)


