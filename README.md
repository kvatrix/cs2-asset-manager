# CS2 Asset Manager для Blender

**Автор аддона: kvatrix**

Аддон для сборки и анимации сцен в Blender 5.0 на Windows x64. Работает с локальной библиотекой моделей, текстур и анимаций.

## Установка

1. Скачай **CS2_Asset_Manager_2.9.0_Windows_x64.zip** из [последнего релиза](../../releases/latest). Установочный архив отличается от `Code → Download ZIP`.
2. Отключи старую версию V1, если она установлена. В Blender открой **Edit → Preferences → Add-ons → Install from Disk** и выбери архив без распаковки.
3. Включи **CS2 Asset Manager V2 – Viewmodel & Face Rig**. В настройках укажи **Assets Folder**, проверь найденные каталоги и нажми **Save Preferences**.
4. В 3D Viewport нажми **N → CS2 Asset Manager**.

## Библиотека

Архив содержит аддон, риг, миниатюры и два собранных модуля Rust. Модели glTF с их `.bin` и текстурами, игровые данные и `CS2_MultiRig_V2.blend` подключаются отдельно. Сохраняй структуру каталогов и относительные пути текстур.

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

Для скинов перчаток нужна библиотека MultiRig с её текстурами. Для функций, читающих данные CS2, укажи в **CS2 Game Folder** каталог `game/csgo` с `pak01_dir.vpk`, если Steam не найден автоматически.

## Работа в сцене

- **Viewmodel** — привязка модели к камере, положение, отзеркаливание и процедурное движение. Для рендера анимированной камеры доступен **Bake Motion**.
- **Hands** — выбор перчаток и рукавов по миниатюрам, износ, сид рисунка, раздельная видимость рук. Используй **Material Preview** для просмотра многослойных материалов.
- **Animations** — последовательность клипов на NLA-дорожке `VM • Timeline`. **Timing** меняет начало и длительность выбранного клипа.
- **Shot FX** — монтаж эффектов по кадрам, выбор места эффекта в 3D-виде и настройка частиц.
- **Face Rig** — [инструкция на русском](CS2_ASSET_MANAGER_FULL_V2/FACE_RIG_RU.md).

## Сборка из исходников

Для обычной установки Rust не нужен. Для пересборки нативных модулей используй Rust stable x86_64-pc-windows-msvc и инструменты сборки MSVC. Закрой Blender перед заменой DLL.

```powershell
cd CS2_ASSET_MANAGER_FULL_V2
rustc --edition 2021 --crate-type cdylib -O -C panic=abort vm_motion.rs -o vm_motion.dll
rustc --edition 2021 --crate-type cdylib -O -C panic=abort vm_fx.rs -o vm_fx.dll
```

Из корня репозитория создай ZIP зафиксированной версии командой `git archive --format=zip -o CS2_Asset_Manager_2.9.0_Windows_x64.zip HEAD CS2_ASSET_MANAGER_FULL_V2`. Внутри архива должна быть одна папка `CS2_ASSET_MANAGER_FULL_V2` с `__init__.py`.

## Сторонние проекты и ссылки

Ссылки из панели Credits: [CS2 Stickers](https://github.com/KeisariKine/cs2-stickers-blender), [Blender CSGO Rigger](https://github.com/mpsterprod/Blender-CSGO-Rigger), [SaturnHitting](https://twitter.com/SaturnHitting).
