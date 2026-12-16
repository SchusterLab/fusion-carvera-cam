# Checking the toolpaths by Fusion's simulation

Fusion's own simulation is the third check, next to `check_cam.py` and the written review ([review.md](review.md)).
It reports what Fusion itself flags, such as the tool, its holder or the machine's Z axis hitting the vise, and it leaves a model of the machined stock, which `sim_check.py` compares with the part, face by face.
Where the stock differs from the part by more than the simulation's accuracy, a toolpath leaves copper or cuts into the part.

The Fusion API can neither run a simulation nor read its stock, so `scripts/sim_ui.ps1` drives the simulation's window, on Windows, through window messages and UI Automation (Windows' interface for reading and pressing controls).
It does not use the real mouse or keyboard, so it does not disturb whoever is using the computer.
Saving the stock needs Windows unlocked and the Fusion canvas unobstructed at
the menu location. Issue reads worked with Fusion behind other windows on the
MAPLE job. Batch the stock exports separately from issue reads.
Only the lock screen of the session Fusion runs in counts: under Remote Desktop, the computer's own console has a lock screen of its own, which does not stop the menu.
The menu also opens only where Fusion's canvas shows on screen: with another window over it, `sim_ui.ps1` says so under `stock_error`, and the user has to bring Fusion to the front for the few minutes the saves take.
Only the lock screen of the session Fusion runs in counts: under Remote Desktop, the computer's own console has a lock screen of its own, which does not stop the menu.
The menu also opens only where Fusion's canvas shows on screen: with another window over it, `sim_ui.ps1` says so under `stock_error`, and the user has to bring Fusion to the front for the few minutes the saves take.

## Running it

Read the issues from each setup on its own, in run order, and save the stock from all the setups simulated together.
Snip-off tabs are the exception: there the stock comes from each setup on its own (see "Snip-off tabs").
With several setups selected, Fusion warns that their work offsets differ, and reports collisions with the vise that each setup's own simulation does not have (on the 30 × 20 × 4 mm test part: 103 errors in the bottom setup together, none alone); those errors touch only the collision checks, so the stock it leaves is right, and its issues are ignored.
A setup simulated on its own starts from the whole stock, not from what the setups before it left, so its stock has only its own cuts in it; the setups together leave the part as they cut it between them, in one save.

For each setup, and then for all of them together (`{'setup': 'all'}`):

1. Start the simulation, with its Issues panel open (a script that is not read-only, so no simulation or other command dialog may be open).
   It refuses a setup with a toolpath not yet generated or out of date, and lists under `empty` the operations Fusion generated but found nothing to cut; report each of those, since an empty operation is one `build` made for a feature it then did not machine:

   ```python
   def run(_context: str):
       runpy.run_path(SCRIPTS + r'\sim_check.py')['simulate']({'setup': 'Top (carvera-cam)'})
   ```

2. Run the UI script from a shell; for all the setups together, with an STL path in a scratch folder, so that it saves the stock:

   ```
   powershell -ExecutionPolicy Bypass -File <SCRIPTS>\sim_ui.ps1
   powershell -ExecutionPolicy Bypass -File <SCRIPTS>\sim_ui.ps1 -Stl <scratch>\stock.stl
   ```

   It waits until the simulation has verified the whole setup, prints the Issues panel's counts and every issue under its operation, and with `-Stl` moves the simulation to its end and saves the stock there to the STL ("Save Stock…" in the canvas's right-click menu, which saves the stock at the playhead), to this computer only.
   After the move to the end, Fusion builds the stock a little at a time, and Save Stock saves it as far as it has got: on a 120 × 250 mm part, a save 3 s after the move left out every operation from the deburr on.
   So the script saves the stock again every few seconds until two saves in a row have the same number of triangles, and lists each save's count under `saves`.
   It prints JSON: `errors`, `warnings`, `issues` (each with the `operation`, the `count`, and the `events`, each a list of what collided, such as `Fixture+Holder`) and any `notices` Fusion showed.
   When it cannot save the stock, such as on a locked screen, it still prints the issues, gives the reason under `stock_error`, and exits with 1: ask the user to unlock the screen, then run it again on the same simulation.

3. Exit the simulation (read-only): `runpy.run_path(SCRIPTS + r'\sim_check.py')['stop']({})`.
   Exiting takes effect after the call returns, so start the next setup's simulation in a separate call; if Fusion refuses that call because a command dialog is open, make it again.

Then write the part's body to an STL (read-only): `runpy.run_path(SCRIPTS + r'\sim_check.py')['export_part']({'path': r'<scratch>\part.stl'})`.
It picks the machined body: the design's own body, which `build` turns in place, or the copy in `carvera-cam part` when `build` copied a body inside a component; pass `body` for a design with several visible bodies.
It meshes the faces to within 0.005 mm (`deviation`), not by Fusion's preset refinements, which coarsen with the body's size and put false rings of overcut round the holes of a long part.
Compare, outside Fusion or inside it:

```
python <SCRIPTS>\sim_check.py <scratch>\part.stl <scratch>\stock.stl
```

`compare` takes several stocks too, and compares the part with what they share, as for stocks saved one setup at a time.

It takes a few seconds for a 30 × 20 mm part at the default 0.05 mm grid, and 2.5 min for the 78 × 130 mm midplate; pass `pitch` (in `compare(args)`) to coarsen it for a large part.

To find where an issue starts, simulate some of a setup's operations alone, from the uncut stock, with `operations`: `simulate({'setup': 'Top (carvera-cam)', 'operations': ['Outline', 'Tab entry holes']})`.
An issue that goes away when an earlier operation is left out comes from the stock that operation leaves.

If a call times out while the simulation starts, Fusion has opened a notice that blocks every MCP call; `sim_ui.ps1` closes notices titled "Info" and reports their text, so run it, then go on.

A simulation that hangs can be closed with Escape in Fusion's window, but that leaves Fusion in the Design workspace.
Switch back with `ui.workspaces.itemById('CAMEnvironment').activate()`.
If the layout sketch's points have gone invalid after that, run `build` again.

## Before the deburrs

Compare the part with the stock as it is before the deburrs, as well as with the finished stock.
The part's model has no deburr chamfers, so in the finished stock each chamfer is overcut, and it cuts away any sliver left along its edge, which the comparison then cannot see.
Before the deburrs, the stock shows those slivers, and an overcut along an edge is a real cut into the part.

`simulate`'s `deburrs: False` leaves out the deburrs, the 2D chamfers named `Deburr…`, and keeps the design's own chamfers (`Chamfers…`), which the model has.
The operations after a deburr still run, so the stock saved at the end is the part as it would be without them:

```python
def run(_context: str):
    runpy.run_path(SCRIPTS + r'\sim_check.py')['simulate']({'setup': 'all', 'deburrs': False})
```

Save its stock with `sim_ui.ps1 -Stl`, and compare it with the part.
With snip-off tabs, the bottom setup's stock is the top setup's stock without the deburrs, made as "Snip-off tabs" says; simulate the bottom setup with `deburrs: False` too, save its stock, and compare it with the part.

Every region of copper left in this comparison is a finding, except those the table under "Reading the comparison" lists; fix the toolpath that should have cut it.
Read the issues from the simulations with the deburrs, since only they run what the programs run.

## Snip-off tabs

With snip-off tabs (conventions.md, "Snip-off tabs"), the setups cannot be simulated together.
The bottom setup holds the part alone, cut out of the stock, while Fusion's simulation keeps the stock round it.
So the bottom setup's stock is the part as the top setup's simulation leaves it, without the deburrs or the tabs, the lab's choice:

1. Turn the tabs off in the top setup's "Outline through (6 mm)" (its `group_tabs` parameter to `false`), and generate it again.
   Without tabs the part comes away from the stock in the simulation, and so does a slug of copper held by tabs inside a through opening, as when the operator snips them.
2. Simulate the top setup on its own with `deburrs: False`, and save its stock with `sim_ui.ps1 -Stl <scratch>\stock_top.stl`.
3. Turn the tabs back on (`group_tabs` to `true`) and generate the outline again, since the program needs them.
4. Run `bottom_stock` (not read-only): it cuts that stock off at the part's box, keeps the largest piece, which drops such slugs, imports it as a hidden mesh body, `carvera-cam snipped part`, and makes it the bottom setup's stock.

   ```python
   def run(_context: str):
       runpy.run_path(SCRIPTS + r'\carvera_cam.py')['bottom_stock']({'stl': r'<scratch>\stock_top.stl'})
   ```

5. Run `generate` again, since the bottom setup's toolpaths now start from that stock.
6. Simulate the bottom setup on its own, and save its stock: it is the finished part, to compare with the part's STL.

**Deburrs that rub the stock.** `generate` leaves out of each deburr the edges where the chamfering bit's body would meet copper the cuts leave, from `check_cam.py`'s model of that copper (rule DB4).
That model misses some copper: on the portaPLUTO midplate, a ledge 0.8 mm wide along a wall, which no end mill reaches, kept copper up to 2.5 mm high, and the simulation flagged the deburr beside it (`Stock+Shoulder`).
For such a deburr, run `deburr_from_stock` with the comparison's JSON and the deburrs' names: it leaves out the edges within 2.5 mm of a region of copper left, and generates them again.

```python
def run(_context: str):
    runpy.run_path(SCRIPTS + r'\carvera_cam.py')['deburr_from_stock']({
        'compare': r'<scratch>\compare.json',
        'operations': [['Bottom (carvera-cam)', 'Deburr pocket floors 3 mm']]})
```

Then run `generate` to post the programs again.

## Reading the comparison

`compare` casts a vertical ray through each column of a grid over the part's footprint and up to 1 mm round it, and compares where each mesh is solid along Z.
The stock further out, such as the frame round a part cut out of larger stock, is left out.
It reports two kinds of region, each with its volume, area, deepest difference along Z (`depth_mm`), width across, Z range and centre, in the design's frame, in mm:

- `left`: copper the part does not have, which a toolpath did not remove;
- `overcut`: copper the part has, which a toolpath removed.

Regions narrower than 0.1 mm or smaller than 0.001 mm³ are only counted (`*_small_regions`, `*_small_volume_mm3`): along each wall the two meshes facet the curve differently, which leaves strips one grid column wide.
Differences under 0.02 mm along Z are the simulation's own accuracy and are left out.

Those one-column strips can also hide a sliver: a skin of copper on a wall thinner than 0.1 mm.
So `compare` also cuts the part and the stock every 0.1 mm up the part (`sliver_dz`), and measures how far the stock's outline stands off the part's at each height.
Copper standing 0.08 mm (`sliver_tol`) to 0.15 mm off a wall is a sliver, listed under `slivers` with its thickness, greatest and mean, its Z range, its footprint and its volume.
Slices 0.1 mm apart meet every sliver taller than 0.1 mm.
The threshold is above the simulated stock's own error: Fusion saves the stock as flat facets, which stand up to 0.07 mm inside a curved wall the toolpath cuts true.
On the portaPLUTO midplate, R3 and R5 corners whose posted toolpath came within 0.014 mm of the wall showed skins of 0.04 to 0.07 mm in the stock.
The same slices find a fin: copper that stands clear of every wall, where the part is empty, and is 0.15 mm or less across.
A pass that stops at a pocket's open edge leaves such a fin along the edge.
A fin has no curved wall behind it for the facets to stand off, so it is listed at any thickness.
On a test plate, fins 0.06 mm and 0.10 mm thick along an open edge were each listed with their thickness and, to within 1%, their volume; a 0.14 mm fin was listed under `left`.
A sliver inside a region listed under `left`, such as a slope's scallops, is left out of `slivers`.
Every sliver is a finding.

A region is a connected patch of columns, so a deburr chamfer round an island's top and a sliver at the island's wall can join into one region whose `depth_mm` is the wall's height; look at its `z_mm` and place before calling it a wall cut back.

Some differences are by design; match each region against `build`'s warnings and the features from `analyze`:

| Region | Expected where |
|---|---|
| overcut, through the part, about 0.2 mm wide round a hole | a thread milled into a hole modelled at its minor diameter |
| overcut, a cone below a blind hole's bottom, as deep as the drill's point | a blind drilled hole without a modelled point |
| overcut, a cone 1.59 mm across and 0.37 mm deep in a pocket floor | a pocket entry hole's dimple |
| overcut, 0.1–0.2 mm deep along an edge | the deburr chamfer, in the finished stock only (see "Before the deburrs") |
| left, in an inside corner, out to the corner radius of the smallest end mill that fits | a sharp or tight inside corner |
| left, a hole's width across, part of the way up the part, under a hole not along Z | a hole into the part's side, which `build` warns that nothing cuts |
| left, a wedge along an edge, as wide as the face is across | a sloped face other than a 45° chamfer up to 1.4375 mm wide, such as a chamfer at another angle, which `build` warns that nothing cuts |
| left, a cone at the bottom of a blind threaded hole | a drill point modelled in a hole that is bored with a flat bottom for the thread mill |

Anything else is a finding: a floor left high or cut low, a wall left thick or cut back, a feature not cut, or stock left beside the part, such as a tab.
The comparison cannot see a missing deburr, since the model's edges are sharp and an edge left sharp matches them; rule DB1 checks the deburr.
Report it with its place and size, find the operation that cut or should have cut there (`check_cam.py`'s `summary`), and treat it as a gap in the checks too (see "Comparing with the other checks").

## Reading the issues

Every error or warning in the Issues panel needs attention, except those of a simulation run on several setups at once, which is why each setup runs alone.
An event names the two things that met: the tool's `Cutter`, `Shaft`, `Shoulder` or `Holder`; the `Stock`; the `Fixture`, which is the modelled vise and fixture plate together; or a part of the machine, named by the axis that carries it: `Z` for the spindle head, `Y` for the bed, which rides on the Y axis, and `Base` for the frame that stays put.
A `Fixture` event in a setup's own simulation means the tool, its holder or the spindle head reaches the vise or the plate: look at the operation's moves near the jaws (rule X1) and at where `build` placed that setup's vise.
`Rapid move into stock` means a rapid, sideways or straight down, meets copper, or grazes it: a drill as wide as the slot it rapids into counts too.
In the bottom setup's `Cut tabs`, it has also come up once or twice on parts whose every rapid there runs in columns the bottom outline had cleared across the tool's width (`PackageMount_K`, `sample-lid-with-tabs-v2-6port10x10`); the move it flags is not yet found, and rule H2 reports nothing there.
`Base+Stock` means the stock itself meets the machine's frame: the bed carries it along the machine's Y axis, so a cut near one end of a long bar moves the bed far enough that the bar's other end reaches the frame (see SKILL.md's "Limits").

Toolpaths made to collide on purpose, on the 30 × 20 × 4 mm test part, show what the simulation catches.
It reports the cutter in the insert on a jaw's face or in the fixture plate beside the vise (`Fixture+Cutter`), the holder and the spindle head beside a jaw on a deep plunge (`Fixture+Holder`, `Fixture+Z`), and the cutter in the raised end of the bed, past the plate (`Y+Cutter`).
With the tool past the bed's edge along the machine's Y axis, where the tool itself meets nothing, it reports `Fixture+Base`, most likely the fixture plate, which the bed carries, running into the frame.
It does not check the machine's travel: the machine model sets no limits on its axes, and a toolpath 600 mm from the part, far beyond the Carvera's travel, raised no issue.
Nor does it check the stock against the vise: stock 250 mm across, wider than the vise's 210 mm opening, simulated without an issue, so only `build`'s warning catches that stock.

## Comparing with the other checks

The simulation, `check_cam.py` and the written review should agree.
A region or issue that neither of the others found is a gap in them: add the rule to `check_cam.py` and its row to [rules.md](rules.md), or the item to [review.md](review.md), as SKILL.md's "Improving the skill" says.
A finding of the others that the simulation contradicts, such as a cut into the part that the stock does not show, points at a wrong rule.
