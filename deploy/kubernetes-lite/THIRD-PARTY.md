# 软件来源

- DataLinkRuntime 源码采用随包附带的 Apache License 2.0。IMAGE-MANIFEST.txt 记录构建提交和镜像标识。
- Control 与 Lite Worker 镜像使用官方 Python 镜像和仓库锁定的 Python 依赖。Web 镜像使用官方 Nginx 镜像，前端构建依赖见仓库的 package-lock.json。
- PostgreSQL 和 RabbitMQ 使用官方容器镜像，上游镜像引用记录在 IMAGE-MANIFEST.txt。镜像中的上游许可文本和通知随镜像保留。
- [Python 镜像](https://github.com/docker-library/python) · [Nginx 镜像](https://github.com/nginx/docker-nginx) · [PostgreSQL 镜像](https://github.com/docker-library/postgres) · [RabbitMQ 镜像](https://github.com/docker-library/rabbitmq)
