# CS2 Asset Manager V3

Модели и анимации из установленной CS2 или локальной библиотеки в Blender 5.0 (Windows x64).

## Установка

1. Скачай [CS2_Asset_Manager_3.0.3_Windows_x64.zip](https://github.com/kvatrix/cs2-asset-manager/releases/download/v3.0.3/CS2_Asset_Manager_3.0.3_Windows_x64.zip). В `Code → Download ZIP` нет конвертера.
2. Отключи V1/V2 в **Edit → Preferences → Add-ons**. Удалять их не нужно. Версии используют общие свойства сцен, включай только одну.
3. Нажми **Install from Disk**, выбери ZIP без распаковки и включи **CS2 Asset Manager V3 – Game & Local**.
4. В 3D Viewport открой **N → CS2 Asset Manager** и выбери источник.

| Источник | Откуда загружаются модели |
|---|---|
| **Auto** | Сначала локальная папка, затем CS2. Для Viewmodel выбирается целиком совместимый комплект. |
| **Game** | Установленная CS2. Запускать игру и распаковывать архивы вручную не нужно. |
| **Local** | Только локальные glTF и GLB, как в V2. |

Аддон ищет CS2 в библиотеках Steam. Если поиск не сработал, укажи папку `game/csgo` с `pak01_dir.vpk` в **CS2 Game Folder**. Для сохранения путей нажми **Save Preferences**.

**Глаза в старых сценах.** Если белки глаз чёрные, выдели персонажа, выбери его цвет глаз и нажми **Add Eyes**. У новых агентов материал настраивается автоматически.

**Переход с 3.0.0.** Кэш агентов обновляется автоматически. Если в сохранённой сцене агент из Game растянулся после Complete IK RIG, в **Object Mode** выдели `IK_CONTROLLER_CS2` и нажми **Armature Operators → Fix Scaling (rigs made before)**. Нужен доступ к установленной CS2. Для старого скелета с изменёнными костями или нестандартными единицами импортируй агента заново.

При первом импорте конвертер готовит выбранную модель и текстуры в фоне. **Esc** отменяет добавление в сцену. Завершение импорта выполняется в Blender. Повторный импорт читает готовые объекты из `%LOCALAPPDATA%\CS2AssetManagerV3`. В настройках можно выбрать другую родительскую папку кэша. После обновления игры модели пересобираются по запросу.

Текстуры связаны с файлами кэша. Перед переносом сцены или удалением кэша выбери **File → External Data → Pack Resources** и сохрани `.blend`.

## Локальная библиотека

V3 подхватывает сохранённые пути к моделям из установленной рядом V2, если в V3 ещё не выбрана библиотека. Для другого набора укажи **Assets Folder** и проверь найденные пути. Три варианта Jumpsuit, рукава Heavy/Jumpsuit и специальные материалы MultiRig требуют локальных файлов. В Game доступны 12 вариантов перчаток и 9 комплектов рукавов. Для материалов MultiRig переключись на Auto или Local.

**Gloves → Bare Arms** импортирует руки без перчаток. Для замены на активном риге используй **Viewmodel → Gloves → Bare Arms**. Во всех режимах, включая Game, нужна локальная модель `bare_arms/v_bare_arms.gltf` с `.bin` и текстурами, либо `v_bare_arms.glb`. Поддерживается также папка `1 view/Arms/Shared`.

Пример расположения файлов под **Assets Folder**:

```text
no anims/
  arms/
    bare_arms/
    glove_sporty/
  weapons/models/
    knife/
    ...
1 view/
  CS2_MultiRig_V2.blend
  Arms/
    CT/Sleeves/
    T/Sleeves/
```

Для функций, читающих игровые данные (каталог скинов, библиотека анимаций), нужен доступ к соответствующим VPK независимо от источника моделей.

**Animation Browser** показывает миниатюры и воспроизводит клип при наведении. V3 сначала ищет готовые превью в своём кэше, затем в кэше V2 этого же Blender. При первой настройке подхватывает и папки анимаций BO2 и MW2 из V2. Если превью ещё нет, нажми **Build previews**. Генератор пропустит готовые клипы и сохранит новые превью в кэше V3.

## Работа в сцене

- **Viewmodel** — привязка модели к камере, положение, отзеркаливание и процедурное движение. Для рендера анимированной камеры доступен **Bake Motion**.
- **Hands** — выбор перчаток и рукавов по миниатюрам, износ, сид рисунка, раздельная видимость рук. Используй **Material Preview** для просмотра многослойных материалов.
- **Animations** — последовательность клипов на NLA-дорожке `VM • Timeline`. **Timing** меняет начало и длительность выбранного клипа.
- **Shot FX** — монтаж эффектов по кадрам, выбор места эффекта в 3D-виде и настройка частиц.
- **Face Rig** — [инструкция на русском](CS2_ASSET_MANAGER_FULL_V3/FACE_RIG_RU.md).

## Сборка из исходников

Для обычной установки Rust не нужен. В Git-копии ветки `v3` выполни `.\build.ps1` из PowerShell с Git, Rust stable x86_64-pc-windows-msvc и MSVC. Скрипт собирает обработчик, проверяет SHA-256 архива [Source 2 Viewer CLI 21.2](https://github.com/ValveResourceFormat/ValveResourceFormat/releases/tag/21.2) и создаёт установочный ZIP в `dist`. Для локального архива: `.\build.ps1 -CliArchive C:\Downloads\cli-windows-x64.zip`.

Для отдельной пересборки DLL закрой Blender и выполни:

```powershell
cd CS2_ASSET_MANAGER_FULL_V3
rustc --edition 2021 --crate-type cdylib -O -C panic=abort vm_motion.rs -o vm_motion.dll
rustc --edition 2021 --crate-type cdylib -O -C panic=abort vm_fx.rs -o vm_fx.dll
```

## Сторонние проекты и ссылки

Экспорт игровых моделей — [ValveResourceFormat / Source 2 Viewer](https://s2v.app/). [Лицензия MIT](CS2_ASSET_MANAGER_FULL_V3/tools/VRF-LICENSE.txt) и [сторонние компоненты](CS2_ASSET_MANAGER_FULL_V3/tools/THIRD_PARTY_NOTICES.txt).

Ссылки из панели Credits: [CS2 Stickers](https://github.com/KeisariKine/cs2-stickers-blender), [Blender CSGO Rigger](https://github.com/mpsterprod/Blender-CSGO-Rigger), [SaturnHitting](https://twitter.com/SaturnHitting).
