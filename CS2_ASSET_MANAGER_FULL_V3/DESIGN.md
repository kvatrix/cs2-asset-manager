# Blender sidebar

V3: a single Setup button above the gallery opens Blender's preferences
directly on the expanded add-on. Keep the segmented Auto / Game / Local
selector, Update and library paths in this window. Use native press, focus
and disabled states. During
conversion reserve a single status line with the time icon and Esc cancellation;
show the active model in the workspace status bar. The preferences use the same
source row, a game folder and a cache location. Only show local model paths
when the selected source uses them. All directory fields use native file browsing.
Place CS:GO Agents below Agents in Auto and Local. Append local portraits
to the existing picker with a CS:GO prefix and show the selected variant
under its portrait. Show All / CS2 / CS:GO above the portrait only when
local CS:GO agents are available. Keep the optional preview build and its progress in Setup.
Use a scale-5 portrait with the agent name as a native gallery button below it.
Reuse the square glove grid and search. Wheel and trackpad scroll the grid;
only a portrait click commits the selection and closes the window.
Above the source selector, align the installed version and Update on a native
row. Repeat this row in the sidebar only during an update. Update becomes Cancel while checking,
downloading and validating. Show one status line, wrapping errors below the row.
When offline, expose Blender's Allow Online Access control next to this action.

Use Blender's native N-panel layout, theme, type, spacing, focus and interaction feedback.
Face Rig is a collapsed peer in CS2 Asset Manager. Selection determines the character.
Show one build action before setup; afterwards group fitted controls and original
expressions separately. Use keyframeable RNA fields and Blender's standard Undo.
Viewport handles use named, non-deforming stick bones in the theme's fourth bone palette.

Viewmodel is a collapsed peer in CS2 Asset Manager. Selecting an imported
part targets its instance without changing the selection. The instance dropdown and
Add share the first row. Copy Settings and Paste Settings share the next row;
Paste opens a native group checklist and is disabled before Copy. Keep camera
and timeline specific to the destination. Camera and local asset choices
precede Import Viewmodel. Model uses the equipment picker's native icon view
(scale 7, popup 6, labels on) for both import and replacement, sharing the
same thumbnails in a single grid. After import show the linked camera, Placement and Motion
disclosures, then Bake Motion or Return to Live. Use native property rows, Undo and
keyframes; the equipment picker also offers direct import before setup. Motion
belongs to the camera-relative rig only, with a single switch for a still pose.
Model & Camera is distinct from the add-on Setup window. Position Hand Pose
between Hands and Animations. Expose one rig creation action, then native
selection, removal, Weapon Offset and matching per-hand attachment sections.
Viewmodel Animations uses one searchable clip picker. Separate the source
range and duration from placement and playback length. Provide a direct
link to the NLA Editor and list the actual strips in frame order. The dedicated
NLA window follows the active instance, showing its Timeline and Overlay tracks
without empty action rows or the muted source library. Show the next
start frame on the append button, and keep selection, timing and reorder controls
together. Hands has independent left/right visibility and a separate glove finish
picker. Mirroring belongs to Placement; visibility follows screen sides unless
Keep Same Hand on Mirror is enabled below the left/right controls.
Ordinary imports use the New / Legacy row for initial visibility. The skin
browser preserves the query across All, New, Legacy and rarity tabs. Prefix
mixed results with their model generation.
Label the seed for the channel it affects: Pattern Seed for a variable
pattern, Wear Seed when only the wear and grunge maps vary.
Stickers is a per-model disclosure below the skin controls in both panels.
Reuse the square picker for the CS2 catalog and Blender's image selector for
custom art. Follow the layer list with Place on Surface and Remove, then native
placement and finish rows. The crosshair and status bar indicate placement;
Esc cancels. Use an isolated, orthographic Material Preview window for
close-up placement with Frame Model and Frame Sticker together. Show the posed
weapon at its natural aspect ratio before camera-plane scaling or mirroring.
Use that same coordinate space for framing, side selection and pointer hits;
leave the scene camera, projection drivers and animation intact. Fit the
player-facing side in 80% of the space clear of the sidebar. View Other Side
changes the view; Move to Other Side belongs to the selected layer. Only the
isolated editor binds left click and drag directly to placement, Ctrl-wheel
to scale and Shift-wheel to rotation. Show these bindings by the picker and
keep numeric placement fields in a collapsed Transform panel. Reuse the
same layer controls and independent sticker clipboard in both views.
Keep the older UV slots in a separate collapsed disclosure.
Use Blender disclosure
rows, native lists and keyframe indicators; no custom viewport overlay.
In Placement, follow Offset Z with three native Rotation X/Y/Z angle rows
before Mirror. Use the same axis lines as Offset (right, depth, up).
One per-instance Unlock Limits toggle above Placement covers both Placement
and Motion. Use draggable numeric fields for signed values.
Place Change Gloves under Duplicate Character. The selection identifies the agent;
disable the button without a separate glove mesh. After equipping, use the finish
label and an adjacent restore arrow. Keep the active agent's name in the gallery
header and exclude first-person hands. In the Gloves equipment tab, Equip uses
the pictured world model; Import adds a separate object.
Gloves use the existing skins window before and after import, with family filters,
search, active selection outline and square Cycles thumbnails. Use the existing
browser colors and 8-unit gutters. Size glove tiles to fill the window at roughly
168 units square with one 24-unit caption row. Keep Wear and Pattern Seed directly
below the chosen skin in Hands; show only controls backed by the local shader.
Sleeves share the same picker and selection behavior, with CT, T and bare
forearms. Place the picker under Gloves before import and in Hands afterwards.
Shot FX follows Animations. Use the same native timeline list, jump and remove
actions. Keep impact placement and style together, with optional timing and
size controls below. Use the native crosshair and status bar during placement;
Esc cancels without changing the existing point. Couple Muzzle Light to
the selected flash and place power, color and radius in Light Settings.

Animation Browser uses the existing dark browser palette, Blender UI scale
and 8-unit gutters. Keep the 34-unit header rows, 13-unit section titles,
12-unit search and 11-unit task labels. Reserve up to 220 units for search,
150 each for blend and index, 200 for preview generation. Wrap controls below
the sections when space runs out. The 128-unit still and its hover animation
share the same square; only the hovered clip plays, at its own preview rate.
