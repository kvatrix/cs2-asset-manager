"""Blender --factory-startup --enable-event-simulate -P tests/agent_scroll.py [-- <legacy>]"""
import os
import sys
import traceback
from pathlib import Path

import addon_utils
import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
addon = addon_utils.enable("CS2_ASSET_MANAGER_FULL_V3", default_set=True)
from CS2_ASSET_MANAGER_FULL_V3 import cs2_browser as browser

bpy.context.preferences.view.show_splash = False
prefs = addon.get_addon_preferences()
prefs.asset_source = 'LOCAL'
prefs.legacy_agents_path = sys.argv[sys.argv.index('--') + 1] if '--' in sys.argv else ''


def steps():
    wm = bpy.context.window_manager
    main = wm.windows[0]
    items = addon.enum_previews_from_directory_items(wm, bpy.context)
    wm.my_previews_enum = items[0][0]
    b = browser._browser
    for cancel in (True, False):
        with bpy.context.temp_override(window=main):
            assert bpy.ops.am.choose_agent() == {'FINISHED'}
        yield .8
        picker = browser._find_window(b.window_ptr)
        assert len(b.shown) == len(items) and b.scroll == 0
        for event in ('WHEELDOWNMOUSE', 'WHEELUPMOUSE') if cancel else ('WHEELDOWNMOUSE',):
            for _ in range(len(items) * 2):
                picker.event_simulate(type=event, value='PRESS', x=100, y=100)
            yield .6
            assert wm.my_previews_enum == items[0][0]
            assert (b.scroll == 0) == (event == 'WHEELUPMOUSE')
        if cancel:
            picker.event_simulate(type='ESC', value='PRESS', x=100, y=100)
        else:
            _, _, x, y, r, t = next(h for h in b.hits if h[:2] == ('cell', len(items) - 1))
            picker.event_simulate(type='LEFTMOUSE', value='PRESS', x=int((x+r)/2), y=int((y+t)/2))
        yield .6
        assert not b.window_ptr and wm.my_previews_enum == items[0 if cancel else -1][0]
    print("PASS agent scroll, cancel and selection:", len(items), flush=True)


run = steps()


def tick():
    try:
        return next(run)
    except StopIteration:
        pass
    except Exception:
        traceback.print_exc()
        sys.stderr.flush()
        os._exit(1)
    bpy.ops.wm.quit_blender()


bpy.app.timers.register(tick, first_interval=.8)
