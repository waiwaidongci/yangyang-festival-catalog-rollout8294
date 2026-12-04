# yangyang-festival-catalog-rollout

展映目录双版本流量互斥与熔断。服务接收电影节导览目录版本相关操作，输出可中止且继续保留已分配队列的导览路由。业务规则、数据对象及变化见 [业务说明](DOMAIN.md)。

## 本地运行

```sh
python3 --version
python3 -m unittest
python3 -m service actions
python3 -m service --db state/demo.sqlite3 demo
python3 -m service --db state/demo.sqlite3 audit
python3 -m service --db state/demo.sqlite3 serve
```

使用 Python 3.11.2。CLI、HTTP 服务和测试仅依赖标准库。已有 pytest 的环境可直接执行 `pytest -q`。

试验入场率加权比较与新版加量/撤回子系统见 [docs/TRIAL.md](docs/TRIAL.md)，可运行 `python3 -m service --db state/trial.sqlite3 demo --scenario fixtures/trial-demo.json` 查看完整步骤。

## 容器

```sh
docker compose up -d --build --wait
docker compose exec api python3 -m service demo
docker compose exec api python3 -m service audit
docker compose down
```

Compose 默认绑定本机端口 19517，命名卷保留数据库。查看 [HTTP 接口](docs/API.md)、[运维说明](docs/OPERATIONS.md)与[业务演示](docs/SCENARIO.md)。
