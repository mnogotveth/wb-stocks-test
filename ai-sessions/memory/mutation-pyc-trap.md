---
name: mutation-pyc-trap
description: "Мутационную проверку гонять только с PYTHONDONTWRITEBYTECODE=1 и чистым __pycache__, иначе тесты и сервис исполняют мутанта"
metadata:
  node_type: memory
  type: feedback
  originSessionId: af1fa1b4-c511-461c-b5eb-d913c525ad73
  modified: 2026-12-09T04:35:33.815Z
---

Мутации и запуск сервиса после мутаций: `PYTHONDONTWRITEBYTECODE=1`, перед настоящей записью в WB удалить `wbstocks/__pycache__/*.pyc` поштучно (хук запрещает `find -delete` и `rm -rf`).

**Why:** 09.12.2026 мутант заменил `skus` на `free` (та же длина), файл вернули в ту же секунду. Python сверяет pyc только по mtime и размеру, поэтому тесты и сервис исполняли мутанта: тот закрепил бы код маркировки чужого размера. Поймал ревьюер, а не мои тесты.

**How to apply:** в цикле [[piece-cycle-scope]] шаг мутаций всегда с этой переменной; после мутаций и перед запуском с `--apply` прогнать тесты с `-p no:cacheprovider` без кэша.
