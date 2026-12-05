"""Publish the local Project Files MCP through Tailscale Funnel."""

import subprocess
import sys
from urllib.parse import urlsplit

from manager_service import Manager, ManagerError, run_json


def enable_funnel(manager):
    executable = manager._tailscale()
    if not executable:
        raise ManagerError("Установите Tailscale для Windows и войдите в свой аккаунт.")

    url = manager.discover_url()
    if not url:
        raise ManagerError("Подключите Tailscale и включите MagicDNS в настройках вашей сети Tailscale.")

    listener = manager.listener()
    if not (listener and listener.settings and listener.settings.url == url and manager.healthy(url)):
        raise ManagerError("Запустите MCP в лаунчере с адресом Tailscale, затем запустите этот файл ещё раз.")

    if manager.funnel_ready(url):
        return url

    config = run_json([str(executable), "serve", "status", "--json"]) or {}
    if "443" in config.get("TCP", {}) or any(key.endswith(":443") for key in config.get("Web", {})):
        raise ManagerError("В Tailscale уже настроен другой сервис на HTTPS-порту 443.")

    subprocess.run([str(executable), "funnel", "--bg", "--https=443", str(manager.port)], check=True)
    if not manager.funnel_ready(url):
        raise ManagerError("Подтвердите включение Funnel в Tailscale и запустите этот файл ещё раз.")
    return url


def main():
    try:
        url = enable_funnel(Manager())
    except subprocess.CalledProcessError as error:
        print("Tailscale вернул ошибку. Проверьте сообщение выше и запустите файл от имени администратора.",
              file=sys.stderr)
        return error.returncode
    except (ManagerError, OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(error, file=sys.stderr)
        return 1

    print(f"Tailscale Funnel активен для {urlsplit(url).hostname}.")
    print(f"Адрес для Gemini: {url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
