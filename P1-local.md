# P1: локальный запуск filerelay

Один Compose-сервис содержит relay и watchdog. Порт 8017 доступен
только через 127.0.0.1 внутри Ubuntu. Данные находятся в Docker volume
`filerelay-polygon_data`, смонтированном в `/app/data`.

При пустом `RELAY_UPLOAD_TOKEN` загрузка и удаление не защищены.
Такой вариант предназначен только для локального использования.

## Шаблон systemd

Перед использованием заменить `@LINUX_USER@`, `@PROJECT_DIR@` и
`@DOCKER_BIN@` на имя пользователя и абсолютные пути целевой машины.
Шаблон нельзя устанавливать с незаменёнными значениями.

```ini
[Unit]
Description=filerelay polygon service
Requires=docker.service
After=docker.service

[Service]
Type=simple
User=@LINUX_USER@
WorkingDirectory=@PROJECT_DIR@
ExecStart=@DOCKER_BIN@ compose up --no-build --no-recreate --exit-code-from filerelay --no-color
ExecStop=@DOCKER_BIN@ compose stop
Restart=always
RestartSec=5
TimeoutStopSec=60

[Install]
WantedBy=multi-user.target
```

Сервисом управляет systemd. Намеренная остановка через systemd не
вызывает автоперезапуск; остановка контейнера извне может его вызвать.

`Restart=always` реагирует на завершение процесса Compose. Docker
healthcheck показывает состояние приложения, но сам не перезапускает
зависшее приложение.

Флаг `--no-recreate` сохраняет существующий контейнер при старте.
Изменения Compose-конфигурации или переменных окружения не применяются
к нему автоматически: их применение нужно планировать отдельно.

Не хранить `.env`, токены и данные в Git. Не удалять Docker volume
при обычной остановке сервиса.
