# Автоматическая регистрация BMI30 в рабочем Hub

На каждой загрузке CM5 служба `bmi30-inventory-prepare.service` восстанавливает штатные unit и публичную конфигурацию агента, включает его автозапуск и запускает `bmi30-agent.service`. Служба использует физический серийный номер CM5. Загрузка с eMMC, обычной USB-копии или аварийной USB поддерживается с прежним именем образа и без интернета. При появлении связи агент обращается к `https://www.teiots.net/bmi30` в штатном цикле.

Полная собственная регистрация сохраняется. Подготовка проверяет соответствие приватного и публичного ключей на самом CM5. При утрате или повреждении токена, неполной паре ключей или переносе образа на другой CM5 агент создаёт новый ключ и токен перед первым сетевым запросом. Заменённые файлы доступны root в `/var/backups/bmi30-agent`. Сохранённая конфигурация с рабочим адресом Hub, стандартными путями и пользовательскими интервалами сохраняется. Новые регистрации и замены ключей проходят правила рабочего Hub. Запуск обратного SSH-туннеля разрешает ответ `approved`. Состояние `pending` не открывает доступ к прибору.

## Добавление в образ

Выпуск с автоматическим check-in включает системный пакет и исходные изменения USB-подготовки. Для отдельной сборки из каталога компонента запустите `python3 build.py bmi30-cm5-inventory-enrollment.tar.gz`. Сборщик сверяет исходники агента 0.2.7, конфигурацию и systemd-unit по закреплённым SHA-256. Архив содержит публичные файлы, службу, зависимости запуска и ссылку для multi-user.target.

Для сборки новой копии смонтируйте целевой корневой раздел в `/mnt/bmi30-image`. Распакуйте публичные файлы поверх подготовленной копии и примените изменение на месте к её сценарию переноса на eMMC. Для текущего производителя аварийной USB используйте `render_adopter` при сборке нового комплекта и для существующей системной копии adopter. Он сохраняет версию и сетевую политику установленного компонента.

```sh
set -eu
mountpoint -q /mnt/bmi30-image
test "$(realpath /mnt/bmi30-image)" != /
sudo tar --numeric-owner --no-overwrite-dir -xzf bmi30-cm5-inventory-enrollment.tar.gz -C /mnt/bmi30-image
sudo python3 adoption_patch.py --migration /mnt/bmi30-image/home/techaid/Documents/utilities/migrate_system_between_disks.sh
if test -f /mnt/bmi30-image/opt/bmi30-usb-recovery/usb_recovery_adopt.py; then
  sudo python3 adoption_patch.py --adopter /mnt/bmi30-image/opt/bmi30-usb-recovery/usb_recovery_adopt.py
fi
```

На работающем приборе после установки системных файлов `systemctl daemon-reload` и `systemctl restart bmi30-inventory-prepare.service` применяют подготовку сразу. Для проверки используйте `systemctl is-enabled bmi30-inventory-prepare.service bmi30-agent.service`, `journalctl -u bmi30-inventory-prepare.service -u bmi30-agent.service` и строку прибора в Hub. Новый образ получает собственную регистрацию во время работы на его CM5.

Автономные тесты из корня репозитория запускаются командой `python -B -m unittest discover -s Runtime/RaspberryPi/system_services/inventory_enrollment -p 'test_*.py' -v`. Для проверки пар используется OpenSSH ssh-keygen. На Windows в тестовом дереве подменяется только создание Linux-ссылки. Цель ссылки в tar проверяется напрямую.
