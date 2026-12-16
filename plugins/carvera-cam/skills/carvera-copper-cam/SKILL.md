---
name: carvera-copper-cam
description: Generate CAM toolpaths in Autodesk Fusion for machining a copper part on SchusterLab's Makera Carvera, following the lab's conventions (Makera and McMaster-Carr tools with the "Copper" preset, the Carvera Community machine and post, a top setup and, when the part needs it, a flipped bottom setup, pre-drilled entry holes, and, when the stock is larger than the part, holding tabs cut by a separate program or snipped off by hand), square the corners of sawn stock so that it can be indicated after flipping, and check existing Carvera toolpaths for crash, spindle-stall and tool-wear risks against the lab's rules and by Fusion's simulation, comparing the simulated stock with the part. Use when the user asks to program, CAM, toolpath or machine a part on the Carvera or Makera, in copper or aluminum, to square stock, or to check, review or verify Carvera toolpaths. Needs the Fusion MCP server.
---

# Carvera copper toolpaths

This skill turns a Fusion design of a 2.5-axis part into a ready-to-post Carvera program, in the lab's style.
It makes one setup or two (the top, then the part flipped), every operation with tools from Makera and McMaster-Carr and the lab's feeds, and one NC program per setup, `<user>_<part>_top` and `<user>_<part>_bottom`, plus `<user>_<part>_tabs` when the part is cut out of larger stock, where `<user>` is the initials or name of the person the programs are for.
How it machines the part depends on the stock (see "Machining strategy").
The same programs machine aluminum: run them with the Carvera's feed and spindle overrides at 200%.
It also checks existing toolpaths, the lab's own as well as those it generates, against the lab's rules for avoiding crashes, spindle stalls and tool wear (see "Checking existing toolpaths").
By default it then runs Fusion's simulation of each setup, reads the collisions Fusion flags, and compares the stock the simulation leaves with the part (see [references/simulation.md](references/simulation.md)).

A 2.5-axis part is one whose features are all reached straight down the Z axis from the top or from the bottom: pockets, holes, outlines and through windows.
The skill does not cut side features, undercuts or 3D surfaces.

## Multiple parts on one plate

When the stock stays intact between sites, make a master Fusion design in the
job project. Locate the actual bodies in a single plate frame, including the Z
allowance for parts of different thickness. Record the physical flip axis,
datum A for XY, datum B for angular alignment, and the untouched Z reference
for each face. A two-hole alignment requires an operator or a separately
validated probing cycle.

Use `scripts/native_stages.py` inside Fusion. Call `build_site` for each placed
body with its own site label and a fresh generator namespace. It builds editable
operations and defers NC program creation. Assign each operation to exactly
one ordered stage with `program`. Preserve machining dependencies within each
site. Split stages at the flip, a required ATC reload, or the glue-and-release
step. Record the physical cutters and slot numbers for each stage, including
separate rough and fresh finish cutters of identical diameter. Use `assign_slot`
for stage-specific tool numbering and retain the cutting preset.

For the pinned Carvera post, `plate_post` takes the verified travel clearance
in mm. Use native Manual NC Stop operations at operator interventions. Read
back the NC operation order, generate the toolpaths and post each NC program
directly from Fusion. Check the emitted pause locations, tool selection and
Z-only retract before XY travel, as well as cuts, feeds, speeds, fixture
clearance and stock reference. Recheck after tool or geometry edits.
Run the machine simulations on the job geometry. For the Windows helper,
batch simulated-stock exports while the Fusion canvas is unobstructed.
Record which simulations and exports completed.

Save and reopen the master before delivery. Verify that every cutting
operation retains its geometry selections and can regenerate and post.
Fusion can retain a cached toolpath after a hole face or height reference
has gone missing. Check each bottom finishing footprint against its site
and the requested face depth. A valid Fusion toolpath can extend across the
entire stock when the bottom finishing pocket is open.

In posted-code checks, interpret S words in their command context.
`M851 S100` sets accessory PWM. `M6 S` specifies shank size. Compare spindle
RPM at cutting moves against the source CAM and require a positive explicit
spindle speed on restart after an operator stop.

## Machining strategy

The stock decides how the part is machined, and `build` works it out from the stock's size and the part's features:

| Stock | How the part is held | Programs, two setups | Programs, one setup |
|---|---|---|---|
| larger than the part in both X and Y, by 6.175 mm or more on every side (9 mm where the 6 mm end mill roughs) | by tabs to the stock round it | `_top`, `_bottom`, `_tabs` (no `_tabs` where the 6 mm end mill roughs) | `_top`, `_tabs` |
| the part's own size along one side, longer along the other, and the part longer than the jaws are wide (95.5 mm) | by its own sides, in the jaws | `_top`, `_bottom` | `_top` |
| the part's own X and Y size | by its own sides, in the jaws | `_top`, `_bottom` | `_top` |

`build` refuses any other stock.

**Window machining** cuts the part out of larger stock: an outline cut round the part leaves four tabs holding it to the stock, and the last program, `_tabs`, cuts them. Before `_tabs` runs, the operator hot-glues the part to the stock round it, so that the freed part stays put. With two setups the tabs sit at mid-thickness, and with one on the part's bottom face.

**Snip-off tabs** replace the tab program when the 6 mm end mill roughs (see `rough`) a part with two setups and at least 0.3 mm of stock below it.
The top program ends by cutting the outline through the stock, leaving tabs only in the stock below the part.
The operator snips them, and the bottom program holds the part alone, by its X faces, and faces the tabs' stubs off.
The programs are `_top` and `_bottom`; [references/conventions.md](references/conventions.md), "Snip-off tabs", has the details.

**Stock that fits the part along one side** holds the part by those sides in the jaws; cuts through the whole stock free its ends first, and there are no tabs.

**Stock of the part's own size** needs no outline cut and no tabs: the vise holds the part itself, so its outline must be that rectangle.

**One setup** is enough when nothing opens at the bottom face, since through holes and windows are cut from the top; the bottom face is then left as the stock was, and not deburred. Pass `"sides": 2` to machine it anyway, to face it or to deburr its edges.

**No tool may enter the vise**, its jaws or the 1.9 mm ledge under the stock along each jaw: `build` tests each planned cut against the modelled vise and stops with an error naming the cut, and the check's rule X1 tests the G-code.

[references/conventions.md](references/conventions.md), "Setups", has the details of each.

## What the generator does

`scripts/carvera_cam.py` runs inside Fusion's Python; its functions each take one dict of arguments:

| Entry point | What it does |
|---|---|
| `analyze(args)` | Recognizes the part's holes, tapped holes, pocket floors, through windows and faces, and prints them as JSON. Changes nothing. |
| `build(args)` | Deletes what an earlier build made (setups ending in `(carvera-cam)`, and the `carvera-cam` sketches and planes), then creates the setups, tools, operations and NC programs. It orders each setup's operations for the fewest tool changes, keeping each one after those it depends on (conventions.md, "Run order"). Does not compute toolpaths. |
| `generate(args)` | Computes the toolpaths within a time budget and reports each operation's errors, warnings and machining time. |
| `status(args)` | Reports, without changing anything, which operations Fusion is generating and how far it has got, which have no valid toolpath yet, and which have errors. It returns at once and runs from a read-only script, so it works while Fusion is busy (see "6. Generate the toolpaths"). |
| `square(args)` | Models sawn stock with its corners cut square and to size, in a new document, and builds the program that cuts them (see "Squaring the stock"). |
| `bottom_stock(args)` | With snip-off tabs, makes the part as the top setup's simulation leaves it the bottom setup's stock (see [references/simulation.md](references/simulation.md), "Snip-off tabs"). |
| `deburr_from_stock(args)` | Leaves out of the deburrs the edges beside copper the simulated stock keeps, which the simulation flags as `Stock+Shoulder` (see the same section). |

`scripts/check_cam.py` has `check(args)`, the toolpath check, and `summary(args)`, which lists each operation's tool, time, cut length, depth, extent and plunge points from the G-code, for comparing two builds.

`scripts/sim_check.py` and `scripts/sim_ui.ps1` check the toolpaths by Fusion's own simulation: they run it on each setup, read the collisions and other issues Fusion flags, save the stock it leaves, and compare that stock with the part (see [references/simulation.md](references/simulation.md)).

The toolpaths are checked by `scripts/check_cam.py`'s rules, by reading them for what no rule covers as [references/review.md](references/review.md) describes, and then by Fusion's simulation, which shows whether the stock it leaves is the part.
By default the skill does all of these, compares the results, and improves whatever falls short (see "Improving the skill").

The lab's conventions it applies are in [references/conventions.md](references/conventions.md); read that file before changing any parameter.

## Workflow

### 1. Open the part

Find the document with the Fusion MCP `read` tool (`queryType: "document"`, `operation: "search"`) and open it with `execute` (`featureType: "document"`, `operation: "open"`).
Never save the document unless the user asks; the user reviews the toolpaths first.

### 2. Run the analysis

Every call to the generator goes through a short stub passed to the Fusion MCP `execute` tool as a `script`.
`SCRIPTS` is this skill's `scripts` folder, as an absolute Windows path:

```python
import runpy
SCRIPTS = r'<absolute path of this skill>\scripts'

def run(_context: str):
    runpy.run_path(SCRIPTS + r'\carvera_cam.py')['analyze']({})
```

Pass `readOnly: true` for `analyze`, since it changes nothing.
If the design has more than one visible solid body, pass `{"body": "<name>"}`.
A body in the root component goes by its name, and a body inside a component by its path, `<occurrence>/<body>`, such as `Nut:1/Body1`, so that a part named like the bodies of the screws and nuts inserted round it can still be picked.

The JSON lists, among other things:

- `size_mm`: the part's bounding box, with Z its thickness;
- `holes`: groups of holes by diameter, side (`top`, `bottom`, or `none` when closed at both ends), through or blind, and `thread`, the thread read from a tapped Hole feature;
- `tap_candidate`: the hole's thread: the one its tapped Hole feature names, or, for a plain hole, a thread whose minor diameter matches it;
- `floors`: pocket floors and the faces level with the part's top or bottom (the two outer faces, and any other face at that height, such as a boss's top), each with its smallest inside-corner radius (0 for a sharp corner, null when the walls have no inside corners), `side_open` for a pocket open to the side of the part, and `shelf` for a floor that steps down into a deeper pocket;
- `windows`: the openings through the part that are not round holes or pieces of them, however their walls are built, each with its smallest inside corner and, under `under`, how deep below each face it starts, at the floor of the pocket it opens in;
- `side_holes`: holes whose axis does not run along Z, which nothing cuts, each with its diameter, the middle of its axis and the axis's direction;
- `chamfers`: the 45° chamfers and countersinks the design models, flat or cones about Z, each with a level face along its edge on the side it faces and walls along its other edge, and at most 1.4375 mm wide, with its side (`top` or `bottom`), width and heights; `build` cuts them with the chamfering bit (see Limits);
- `sloped_faces`: the other faces neither level nor upright, such as chamfers at another angle or wider, each with a point on it, its area, its slope from level, its width and its side; `build` roughs them with a 3D adaptive clearing and finishes them with a ball end mill (see references/conventions.md, "Sloped faces");
- `tab_z`: the height of the tab band's centre that `build` will use with two setups: halfway between the part's top and bottom, unless a pocket open to the side is at that height and within an end mill's width of a tab. `tab_z_one_sided` is the same with one setup: the band on the part's bottom face, or the lowest height above it clear of such pockets.
- `top`, `turned_over` and `features_per_face`: the design's face machined first, as the top (`+Z`, `-Z`, `+X`, `-X`, `+Y` or `-Y`), whether that face is the design's bottom (`-Z`), and the features (pocket floors and blind holes; through holes and windows count for neither face) on the top and bottom faces as the part is machined. Without a `top` argument, whichever of the design's top and bottom faces has more features goes up, so `turned_over` is true when the bottom has more. When the part is turned, the rest of the JSON describes the turned part, turned about its centre: turned over (`-Z`), its y and z are mirrored about the centre; with a side up, the part is turned a quarter about the design's Y axis (`+X`, `-X`) or X axis (`+Y`, `-Y`).

### 3. Agree the plan with the user

Before building, confirm with the user, briefly and in one message:

- **Squaring the stock.** When the part needs two setups and the stock is sawn, suggest squaring the stock's corners first (see "Squaring the stock"). The operator indicates to those corners after flipping the stock, so the bottom setup lines up with the top. If the user agrees, ask for the sawn stock's size, its tolerance, the squared size, and which edges the vise clamps, the short or the long ones; make that program before this part's. This part's stock is then the squared size.
- **Stock.** Ask whether the stock has the same X and Y size as the part, and whether it has the same thickness, and, for each that differs, the stock's dimensions. The answers and `analyze`'s features decide the machining strategy (see "Machining strategy"): tell the user which one `build` will use, the setups and programs it makes, and, with one setup, that the bottom face stays as the stock left it and is not deburred. For stock of the part's size along a side, pass the part's `size_mm` value for that side, as `analyze` printed it, in the design's axes. The lab's usual stock is a 2″ × 150 mm bar (50.8 × 150 mm), 6.35 mm or 19 mm thick, or a 150 × 150 mm plate about 6.2 mm thick. Where the part sits in the stock is in [references/conventions.md](references/conventions.md), "Setups"; with two setups, `bottom` (below) moves it in the stock's thickness, which shifts facing time between the top and bottom programs, so the user can choose when to come back to flip the stock.
- **Taps.** Lab parts mark tapped holes with Fusion's Hole command, Tapped type, threads not modeled, which leaves a plain hole at the minor diameter. `build` reads that thread data itself. For a plain hole with a `tap_candidate` (one whose `thread` is empty), ask whether it is tapped, and pass the answer as `taps`, keyed by the diameter exactly as `analyze` printed it, for example `{"1.623": "M2"}`. Supported threads: M2, M2.5, M3 and M4; their pre-drilling and thread-milling settings are in [references/threads.toml](references/threads.toml).
- **Tab height**, in window machining, if `analyze` moved `tab_z` (or, with one setup, `tab_z_one_sided`) because a pocket opens to the side; the user may prefer another height, passed as `tab_z`.
- **Whose programs.** Every NC program's name and file start with the user's initials or name. Without `user`, `build` uses the initials of the Fusion account's name: tell the user what those are, and pass `user` if they want something else.
- **A Part design becomes a Hybrid one.** `build` adds components, which a Part design cannot hold, so it switches the design to Hybrid, which keeps its modelling, and warns. Saving the document keeps the change.
- **What `build` adds to the design**: a `carvera-cam` sketch (entry points, corner chains and tab spans), section sketches for shelves, planar patches for the facing (`carvera-cam faces`), the tabs as bodies (`carvera-cam tabs`), and a model of the lab's Saunders fixture and vise per setup, so that the simulation checks the tool against them. It redraws them on every build, and hides all but the part.
- **The machine and post** come from the Carvera Community's repository on GitHub. The first build after each new upstream machine uploads its 3D model, with the lab's bed recess, to a Fusion project named `carvera-cam` in the user's hub; say so the first time.
- **Which face is the top.** If `top` is not `+Z`, say which of the design's faces is machined first. `build` then turns the design's body in place with a Move feature, `carvera-cam turn`, which the next build deletes, turning the body back; saving the document keeps it turned. A body inside a component, or in a design without a timeline, is copied instead, turned, into a `carvera-cam part` component, with the design's body hidden; that copy is not deburred (see "API facts the skill relies on"). Pass `top` (`+Z`, `-Z`, `+X`, `-X`, `+Y` or `-Y`) to choose the face yourself, as for a part modelled lying on its side; give `stock` in the design's axes all the same. `build` likewise turns the body a quarter about Z when stock fits the part along its X only, and reports `quarter_turned`.
Pass `quarter_turn: -90` to turn it the other way, which swaps the part's ends between the machine's front and back.
- **Dimples.** A closed pocket's entry hole, and the pre-drill of a blind hole the end mill bores, leave a cone-shaped dimple in the floor, 1.59 mm across and 0.37 mm deep; a blind drilled hole leaves the drill's point below its bottom unless the design models it. `build` lists each. Say so, and go on unless the user objects.
- **Anything skipped or doubtful**, such as sharp inside corners, holes no tool fits, or more than six tools (the Carvera's automatic tool changer holds six; the seventh and later need a manual change).

### 4. Build

Always do steps 7 and 8 after this one, without asking, unless the user asks to skip them: every run of the skill checks the toolpaths, reviews them and compares the simulated stock with the part.
Build the part in the user's document:

```python
def run(_context: str):
    runpy.run_path(SCRIPTS + r'\carvera_cam.py')['build']({
        'stock': {'x': 50.8, 'y': 150, 'z': 6.35},
        'taps': {'1.623': 'M2'},
        'name': '<part name for the NC programs>',
        'user': '<initials or name>',
    })
```

Other arguments: `body`, `sides` (1 or 2 setups; by default 2 when the bottom has features to cut, such as pocket floors, holes or the design's chamfers, or stock to face, else 1), `face` (face off the stock above and below the part, default true), `chamfer` (deburr the machined edges: the outer faces', the pocket floors' where walls fall away from them, and those of holes under counterbores; default true; the design's own chamfers are cut either way), `fixture` (model the vise, default true), `tab_width` (default 5 mm, or 3 mm for snip-off tabs), `top` (the design's face to machine first; see "Which face is the top"), `tab_z` (the tab band's centre, in mm, along the design's axis that `top` names), `ball` (the ball end mill that finishes sloped faces, in mm: 3.175, the default, or 6, Makera's "Two Flute Ball Nose Bit for Metal - 6mm"), `finish` (default true; false leaves out the finishing passes, T3's, so that the rough passes cut the faces, floors and walls to size and the next tool takes slot T3), `ball_stepover` (the ball end mill's pass spacing on sloped faces, in mm: wider is faster and leaves higher scallops; default 0.2 mm for the 3.175 mm ball, 0.35 mm for the 6 mm one), `rough` (3.175 or 6; by default 6 for a part thicker than the 3.175 mm end mill's 12 mm flute, else 3.175; with 6, the 6 mm end mill roughs the outline, face, pockets, windows and slopes first, and each setup has a collet change by hand; see references/conventions.md, "Roughing with the 6 mm end mill"), `snip_tabs` (default true: snip-off tabs where the 6 mm end mill roughs and the part allows them), `tabs` (the number of holding tabs; default 4, or 8 on a part 100 mm long or more), `tap_drills` (a thread's pre-drill for this part only, by its library description, in place of threads.toml's, such as `{"M2": "1.6*9.7mm Drill"}`), and in `stock`, `y_mode` (default `back`), `y_offset` (default 10 mm), `x_mode` (`left`, `right` or the default `center`), `x_offset` (default 10 mm), `bottom`, `origin` (the top setup's origin corner, default `top 2`), and `end` and `jaws` for stock held by its sides.
`end`, such as `{"-Y": 0.2}`, names one of the part's ends in the design's axes and how far past it the stock reaches, in mm; by default the part is centred along the stock (conventions.md, "Setups").
`jaws`, such as `{"-Y": 59.3}`, moves the jaws' centre that far from the stock's middle towards one of the part's ends, for a part whose sides are straight only away from its middle; by default the jaws grip the stock's middle.
`bottom` is the stock left below the part, in mm; the default centres the part in the stock's thickness with two setups, and is 0 with one.
With two setups, it sets how long the top program runs before the operator flips the stock: more stock below the part moves facing time from the top program to the bottom one.
`build` prints the machining strategy (`strategy`: the number of `sides`, whether there is an `outline` cut with tabs, and whether the vise holds the part by its sides while `ends` cuts free its ends), whether it turned the part a quarter (`quarter_turned`), the tool slots, the operations, the tab layout, the number of pocket entry holes and any warnings; it takes about 10 seconds.
Call `build` and `generate` in separate MCP calls: a call that runs longer than about a minute times out.

### 5. Look at the part in Fusion

Look at the part with a screenshot (the MCP `read` tool), to see any feature `build` warned about, and the toolpaths of the operations in question.
After `build` the Manufacture workspace is active, so a script reaches the design with `doc.products.itemByProductType('DesignProductType')`, not `app.activeProduct`.
The default screenshot shows the whole fixture plate, with the part small; aim the camera at the part first:

```python
app = adsk.core.Application.get()
des = adsk.fusion.Design.cast(app.activeDocument.products.itemByProductType('DesignProductType'))
body = des.rootComponent.bRepBodies.itemByName('<the body's name>')
vp = app.activeViewport
c = vp.camera
bb = body.boundingBox
t = adsk.core.Point3D.create((bb.minPoint.x + bb.maxPoint.x) / 2, (bb.minPoint.y + bb.maxPoint.y) / 2, bb.maxPoint.z)
c.target, c.eye, c.upVector = t, adsk.core.Point3D.create(t.x, t.y, t.z + 20), adsk.core.Vector3D.create(0, 1, 0)
c.isFitView = False
c.viewExtents = 1.2 * max(bb.maxPoint.x - bb.minPoint.x, bb.maxPoint.y - bb.minPoint.y)  # cm
vp.camera = c
```

When `build` turned the part over, the body is the design's own, turned by `carvera-cam turn` (or, for a body inside a component, the copy in the `carvera-cam part` component).
To show an operation's toolpath in the screenshot, select it: `app.userInterface.activeSelections.add(op)`.

### 6. Generate the toolpaths

```python
def run(_context: str):
    runpy.run_path(SCRIPTS + r'\carvera_cam.py')['generate']({'budget': 50})
```

If it prints `"status": "running"`, Fusion goes on generating after the call returns.
Check its progress with `status` about every 10 s, from a read-only script:

```python
def run(_context: str):
    runpy.run_path(SCRIPTS + r'\carvera_cam.py')['status']({})
```

It prints `idle`, the operations Fusion is generating with its progress, the ones without a valid toolpath under `invalid`, and those with an error.
`{'all': True}` lists every operation.
Once `idle` is true, call `generate` again: it resumes where it stopped, starting what is left or, when every toolpath is valid, finishing.
Calling `generate` while Fusion is still busy works too, but the call then waits for up to its budget, and you learn nothing until it returns.
`{'budget': 5}` makes it start the work and return.
`{'limit': 8}` starts at most 8 operations per call, which keeps each call short on a large part.
It prints `"status": "partial"`, with the operations not yet generated under `pending`, until every operation has a toolpath.
When done, it reports every operation. If Fusion discards thread-mill passes, it lowers that operation's pass count below the one `build` computed from `threads.toml` and lists the change under `adjusted`; report any such change to the user.
Any operation with `"toolpath": false`, `hasError` or `hasWarning` needs attention before the program is used.

Once every operation has a valid toolpath, `generate` posts every NC program `build` made and lists the `.cnc` files under `posted`, so the files always match the toolpaths.
They go to each program's output folder, Fusion's `NC Programs` folder by default, or to `{'folder': ...}`.
While an operation has no valid toolpath, it posts nothing and says why under `not_posted`.
It also posts nothing while a setup's model or fixture selection is empty, which happened once after a build, for no cause found.
Such a setup leaves the stock off the machine's table, so build again.
Whenever a toolpath changes, by a new build, an edit or a regeneration, run `generate` again, so that it posts the programs again.

### 7. Check and review

Always do this step, without asking, unless the user asks to skip it.

1. Run the toolpath check (see "Checking existing toolpaths").
2. Review the toolpaths as [references/review.md](references/review.md) describes: judge whether each of the checker's findings is real, and look at what no rule checks, the run order, the times, the screenshots and the machine's travel.

Where a check finds a problem, fix the skill (see "Improving the skill"), then build the part again.
To compare a build with an earlier one, as after a change to the skill, `check_cam.py`'s `summary({})` lists every operation's tool, time, cut length, deepest Z, extent and plunge points; run it on both and compare operation by operation.

### 8. Simulate in Fusion

Always do this step, without asking, unless the user asks to skip it.
In the user's document, once its toolpaths pass both checks, follow [references/simulation.md](references/simulation.md): simulate each setup on its own with the machine and read the issues Fusion flags, then simulate all the setups together, save the stock they leave, and compare it with the part (that simulation's issues are ignored: with several setups, Fusion's collision checks are wrong).
With snip-off tabs, simulate the top setup without its tabs or deburrs, give its stock to the bottom setup with `bottom_stock`, generate again, and then simulate the bottom setup, as simulation.md's "Snip-off tabs" says.
Compare the part with the stock saved before the deburrs, too, as simulation.md's "Before the deburrs" says: the part's model has no deburr chamfers, and in the finished stock they cut away the slivers left along the edges.
Every issue, and every difference between the stock and the part that is not by design (that table lists those), needs attention before the program is used: compare it with the two checks' findings, and fix the toolpath or the skill.
This step needs Windows, where `sim_ui.ps1` runs; elsewhere, ask the user to run Fusion's simulation with collision checking on each setup.

### 9. Report

Report to the user, plainly:

- the tool list by slot (T1, T2, …), which slots need a manual tool change, and where in each program the collet changes between 6 mm and 3.175 mm;
- every slot that holds one tool in the top setup and another in the bottom setup, which `build` lists under its warnings: the operator must swap those tools at the flip, so say so plainly;
- the `.cnc` files `generate` last posted, with their paths, and the NC programs' order on the machine: run `_top`; with two setups, flip the part and run `_bottom`; in window machining, hot-glue the part to the stock round it, then run `_tabs` last, which cuts the tabs and frees the part; with snip-off tabs, snip the tabs after `_top`, and clamp the part alone by its X faces for `_bottom`, with the origin on its corner (in Fusion they are named `<user>_<part>_top (carvera-cam)` and so on; the files they write are `<user>_<part>_top.cnc` and so on);
- the total machining time, and that aluminum runs the same programs at 200% feed and spindle override;
- every warning from `build`, `generate` and the check, and every feature the generator did not machine;
- what the simulation flagged in each setup, and where the simulated stock differs from the part beyond the differences by design;
- any change you made to the skill.

## Squaring the stock

Sawn stock has no square edge to indicate to, so after flipping it the bottom setup cannot be lined up with the top.
`square` makes a one-setup program that cuts the stock's corners square and to size.
The operator then holds the stock by them and indicates to them for both of the part's setups.
[references/conventions.md](references/conventions.md), "Squaring the stock", has the geometry and its limits.

```python
def run(_context: str):
    runpy.run_path(SCRIPTS + r'\carvera_cam.py')['square']({
        'stock': {'x': 202, 'y': 155, 'z': 15.9, 'tol': 1},
        'size': {'x': 200, 'y': 152},
        'clamp': 'short',
    })
```

`stock` is the sawn stock's nominal size, and `tol` how far its X and Y may be off it, either way; `size` is the squared size.
`clamp` is the edges the vise clamps, `"short"` or `"long"`; always ask the user, since `square` has no default.
The jaws then open to the stock's size across those edges; past 210 mm, as far as the lab's vise opens, `build` warns.
`square` opens a new, unsaved document and models the squared stock there, as the body `squared stock`.
It then runs `build` on that body, as stock held by its sides, and prints what `build` prints.
The NC program is `<user>_square-<x>x<y>x<z>_top`, unless you pass `name`; `user` is as for `build`.

The middles of the clamped edges stay as sawn.
The cut runs along the other two edges and 10 mm (`notch`) onto each clamped edge from each corner.
It goes through the stock with the 3.175 mm end mill where that end mill's flute reaches, and else with Makera's 6 × 17 mm Spiral O metal end mill, up to 16.5 mm of stock.
The 6 mm end mill needs a 6 mm collet in its tool holder.
Without `"chamfer": true` the cut edges are not deburred, and rule DB1 reports them.
Each pass plunges at its start into at most a 0.5 mm strip of the stock's edge, which rule E4 reports, by design.

Then go on from step 6: generate, check and review, and simulate.
Report as step 9 says, and add where the operator places the origin along the jaws: half the stock's nominal length from the middle of its measured length, so that each end loses the same copper.
The end cut side-mills, in full-depth passes 0.3 mm apart, so that the whole flute cuts.
For 202 × 155 × 15.9 mm stock squared to 200 × 152 mm with the short edges clamped, the program is one operation with the 6 mm end mill as T4: seven side-milling passes, then the last one repeated along the walls as a finishing pass, 24 min in all.

## Improving the skill

When a check shows the toolpaths falling short, fix the skill, not just this part:

- **The generator was wrong:** fix `scripts/carvera_cam.py`, or the convention in [references/conventions.md](references/conventions.md) it follows.
- **The checker missed something, or flagged something wrong:** fix the rule in `scripts/check_cam.py` and its row in [references/rules.md](references/rules.md).
- **The written review missed something:** add it to [references/review.md](references/review.md).
- **The simulation found something both checks missed:** add the rule or the review item that catches it, as [references/simulation.md](references/simulation.md) says.

Then build, generate and check this part again, and the other parts the change touches, to show that the fix works and changes nothing else.
Keep each fix small and about one thing, and never weaken a rule to make a finding go away.

Offer each improvement to the skill's repository, [SchusterLab/fusion-carvera-cam](https://github.com/SchusterLab/fusion-carvera-cam), as a pull request, so that every user gets it.
Ask the user before opening one: it publishes the change.
If the skill's folder is in a clone of that repository, make a branch there; otherwise clone the repository into a scratch folder and make the same change there.
Commit with a message that says what was wrong, the evidence, and the fix, and open the pull request with `gh pr create`.
An installed plugin's folder is overwritten when the plugin updates, so a fix made only there does not last.

## Checking existing toolpaths

`scripts/check_cam.py` checks the toolpaths of the active document against the lab's rules for avoiding crashes, spindle stalls and tool wear, which [references/rules.md](references/rules.md) lists with their thresholds and evidence.
It works on any milling setups: ones the lab programmed by hand, ones `build` made, and either kind after someone has edited them.
For an edited toolpath, rules G1, U1 and TB1 compare every setup's cuts with the part's model, so they catch an edit that cuts into the part, leaves a face uncut or oversize, or cuts a tab before the tab program.
Open the document (Workflow, step 1), then run:

```python
def run(_context: str):
    runpy.run_path(SCRIPTS + r'\check_cam.py')['check']({})
```

`{'setups': ['Setup1']}` checks only the named setups, and then skips G1, U1 and TB1, which need every setup's cuts.
The check takes a few seconds per setup, plus a few seconds at the end to compare the cuts with the part's faces (`(part surfaces)`); if it prints `"status": "running"`, call it again, and it goes on with the steps in `pending`.
It prints every finding with its rule id, its severity (`error` or `warning`), the setup, the operation and a message.
To read each setup's moves, it adds a temporary NC program to the document and deletes it again, so the document then counts as changed: close it without saving unless the user asks otherwise.

Report the errors first, grouped by rule, then the warnings, with the operations each applies to and what rules.md says each guards against.
Errors P1, P2 and P3 mean the toolpaths need regenerating before any other finding can be trusted.
Then, unless the user asks to skip it, check the toolpaths by Fusion's simulation as well ([references/simulation.md](references/simulation.md)), which also works on any milling setups.

## Working with Fusion

**Dialogs.**
- While the user has a command dialog open, such as Sketch or Extrude, `execute` refuses any script that is not read-only: "Cannot perform 'script' while a command dialog is open".
- A read-only script still runs, but only `analyze` and `status` are read-only. `build`, `generate` and `check` all change the document, `check` by adding a temporary NC program.
- Ask the user to close the dialog, and wait for them to say so.
- A modal window, such as Recovered Documents after a crash, blocks every call, read-only ones included: each one times out. Ask the user whether to recover a document from Recovered Documents or close it. `fusion_restart.ps1` does either (see "A crash or a hang").

**Long calls.**
- A call that runs past about a minute times out, but its script goes on running in Fusion, and the next call waits behind it. Send one call at a time, and after a timeout, wait for the script to finish before sending another.
- A call that keeps Fusion busy much longer can crash it. One call that ran `build` and then `generate` on the sample puck did both. Keep `build`, `generate` and `check` in separate calls, and let `generate` resume over several.
- Never ask Fusion to generate a toolpath that is still valid: it opens a "No operation needs to be generated" message box, which blocks every later call until someone presses OK. `generate` asks only for toolpaths that are missing or out of date.
- Never start a thread, or fire custom events, from a script to watch Fusion. A thread that fired a custom event every 10 s, to report on the midplate's toolpaths while they generated, crashed Fusion, and `fireCustomEvent` returned False in scripts the MCP server runs. Watch from outside with `status`, one short read-only call at a time.
- Keep an edit that deletes what operations refer to, such as their sketch points or other operations, in a call of its own, and start generating in the next call. One call that recreated the midplate's entry points and their drilling, then started generating, crashed Fusion.
- An operation whose generation fails can leave the ones after it pending for good, with no toolpath and none on the way.
  On the midplate's bottom, a failed "Pocket corners 2" held up the whole setup.
  Clear the setup's toolpaths with `cam.clearToolpath(setup)`, fix the failed operation, and run `generate` again.
- Don't make Fusion regenerate one operation over and over in a call, as when trying a parameter at several values: one that regenerated three chamfers at nine tip offsets each kept Fusion busy for 45 minutes, until it was stopped. Bound every wait for a toolpath, as `generate` does, and try a few values per call.
- A call that may run past a minute, such as `build` on a large part, should write what it prints to a file, with `faulthandler` on, so that a crash still leaves the Python line it crashed at:

  ```python
  import faulthandler, io, contextlib
  LOG = r'<scratch folder>\build'

  def run(_context: str):
      faulthandler.enable(open(LOG + '_fault.txt', 'w'), all_threads=True)
      out = io.StringIO()
      with contextlib.redirect_stdout(out):
          runpy.run_path(SCRIPTS + r'\carvera_cam.py')['build']({...})
      open(LOG + '.txt', 'w', encoding='utf-8').write(out.getvalue())
      faulthandler.disable()
  ```

  Then wait for `build.txt` outside Fusion with `powershell -ExecutionPolicy Bypass -File fusion_restart.ps1 -Wait <scratch folder>\build.txt`: it prints `done` when the file appears, `crashed` when Fusion is gone or its error report opens, or `timeout`.
  The file must not exist before the call, or the wait ends at once: give each call's log a new name.

**A failed call.**
- When a script fails, Fusion undoes what it did. A script that made the document's CAM product and then failed, such as a `build` that stopped on the part's shape, or a call that ran `build` and then failed in code of its own, leaves the document with no working workspace: every later `build` in it fails with "InternalValidationError : pCurrentSession". Close the document without saving and make a new copy.
- `build` checks the stock against the part before it makes the CAM product, so a stock it refuses does not do this.

**Building again.**
- A second `build` in the same Fusion session can leave every operation of the chamfering bit failing to generate, with "Could not generate the toolpath because of an unexpected error". The other operations generate as usual.
- The first build after a restart generates them; a later one may or may not.
- When it happens, restart Fusion (see "A crash or a hang"), open the part again and build once.

**A crash or a hang.**
`scripts/fusion_restart.ps1` (Windows only) tells what state Fusion is in, and starts it again.
1. When calls keep timing out, or the file a long call writes never appears, run `powershell -ExecutionPolicy Bypass -File fusion_restart.ps1 -Status` twice, a few seconds apart:
   - Fusion runs and its CPU seconds climb: it is busy, so wait. A window that does not respond only means that a script is still running.
   - Fusion runs, but its CPU seconds hardly move for minutes: it hangs. Stopping it loses every unsaved document apart from its crash recovery, so ask the user first, unless only throwaway copies are open.
   - Fusion is gone, or `error_dialog` is true (the "Fusion Error Report" window, `cer_dialog.exe`): it crashed. Unsaved documents are lost apart from their crash recovery.
2. Restart it with `fusion_restart.ps1 -Throwaway <creationId>,<creationId>`, adding `-Stop` for a Fusion that hangs. It closes the error report, clears the crash-recovery entries of the throwaway copies you name, by the `creationId` you noted when you made each, starts Fusion from its Start-menu shortcut, and waits until it is ready. Otherwise the Recovered Documents window opens on start and blocks every call.
   - The entry of a cloud document opened from the user's project can carry no `creationId`. Name such a document in `-Throwaway` by its name instead, and only when all its unsaved changes are the build's.
   - It lists every other recovery entry under `kept`, and leaves it. Such an entry may hold the user's own unsaved work: ask the user what to do with it before the next call, since its window blocks every call until someone closes it.
   - The entries are in `%LOCALAPPDATA%\Autodesk\Autodesk Fusion 360\<user id>\CrashRecovery`. `AutoSavedFileList.xml` has one element per document, with its `Name`, its `DocGuid` (the document's `creationId`) and its `RecoveryPath`, a `.backup` file. The documents open in a running Fusion have entries too (`Fusion_PID` is that process's id), and stopping Fusion turns them into recoveries.
   - Add `-CloseRecovery` to close the Recovered Documents window that then opens for the kept entries; closing it keeps their recovery files. Alone, `-CloseRecovery` closes that window in a running Fusion.
   - Add `-Recover <name>` to open the kept entry whose file name starts with `<name>`, such as the user's document, instead: it waits until Fusion shows it, and lists every entry with the time it was saved. Alone, it does the same in a running Fusion.
     The recovered document is a new, unsaved one named `<name> (~recovered)`, with a new `creationId`, and holds what Fusion had autosaved when it crashed. Check what it holds before going on, and save it only when the user asks.
3. Open the part again, make a new throwaway copy where one was lost, and go on from the step that crashed.
4. If it was a call that crashed, read the `faulthandler` file it wrote: its first lines name the Python line Fusion crashed at.
   A crash that comes back at the same line is a bug in the skill: fix it (see "Improving the skill").
   It may follow an update: Fusion updates itself when it starts, and the version number (`app.version`) and the `webdeploy` folder in the trace change.
   Fusion 2706.1.14 crashed with an access violation where `build` set a height's reference geometry, or an open chain of sketch curves, on an operation's input; `build` sets those on the operation once it is made.
   To find such a line, log each operation's name to a file before `Builder.make` makes it, and apply a doubtful selection to a throwaway operation one variant at a time, logging each before Fusion runs it.
5. On the 78 × 130 mm portaPLUTO midplate, Fusion crashed with an access violation in `applyCurveSelections`, at the bottom setup's passes along open pockets' walls, when `build` ran again in a document that already had a build. Each time, `build` in a fresh copy of the part ran through, so build a large part in a fresh copy: import the part again (`importManager.importToNewDocument`) rather than build twice in one document.

**API facts the skill relies on.**
- A Part design holds only one component, so `build` switches it to Hybrid (`design.designIntent`).
- Each setup shows or hides the machine through `setup.visibilityManager` (`machineVisible`, `machineBaseVisible`); hidden, it stays the setup's machine.
- A new 2D pocket keeps a 0.2 mm `maximumStepdown` even with the tool's stepdown in use; set it to `tool_stepdown`.
- A 2D pocket's rest machining (`useRestMachining`) goes by an earlier tool's diameter, not by the stock earlier operations left. It cannot skip stock that is already gone.
- A 2D contour can rest-machine too (`useRestMachining`), with the same limit. It has no ramp type: `doRamp` ramps down a whole lap along the contour to each depth, which doubles its path.
- A 2D adaptive's `minimumCuttingRadius` defaults to a tenth of the tool's width, which leaves thin walls of copper in corners near the tool's radius; `build` sets 0. Its `pockets_detectOpenPockets` defaults to true, and then the tool enters an edge Fusion takes for open from outside, at rapid; `build` sets false.
- A 3D adaptive whose stock is the rest from earlier operations knows the stock they leave, such as the outline cut's slot, where the 2D adaptive does not.
- A setup's stock can be a mesh body: `job_stockMode` `'solid'` with the body in `job_stockSolid`. `bottom_stock` imports the mesh through a base feature.
- On a body turned by the `carvera-cam turn` Move feature, Fusion 2706.1.17 drilled some documents' hole faces where they were before the turn, mirrored across the part, while every other operation followed the faces. Switching to another document and back fixes it, so `build` does that after a turn; `generate` also drills at sketch points any drill that still misses its faces, and lists it under `adjusted`.
- A 2D pocket's stock contours (`useStockContours` and the `stockContours` closed chains) limit it to where stock is left; a closed chain inside another one takes its area out. They work with the `predrill` ramp.
- An operation's feed height defaults to 5 mm above its top height (`feedHeight_offset`), and the tool feeds down from there at the plunge rate. `build` sets 1 mm. Fusion raises the feed height to the ramp clearance height (`rampClearanceHeight`, 2.5 mm by default) plus the vertical lead-in radius, so `build` sets the ramp clearance to 0.5 mm.
- A script cannot read a pattern feature's `inputEntities`: it fails with "Didn't roll editing feature back". The skill matches patterned faces by radius instead.
- `HoleFeature` has no `isTapped`; use `holeTapType`.
- Fusion's 2D chamfer fails with "Could not generate the toolpath because of an unexpected error" on every face when the setup's model is a copy of the part's body, made by a base feature or by Copy/Paste, in the root component or in one of its own; with the design's own body as the model, turned by a Move feature, it works (Fusion 2706.1.17). So `build` turns the design's body rather than a copy.
- A Move feature keeps the moved body's face `tempId`s.
- An empty 2D chamfer toolpath ("Empty toolpath") means Fusion found no edge to follow, as on a sliver of floor where a hole cuts a pocket's corner; `generate` suppresses such a deburr and lists it under `adjusted`.
- A Hole feature whose body is gone, as after mirroring the body into a new one and removing the original, fails on `sideFaces` with "InternalValidationError : xlBody". The skill finds the copies' tapped holes by the feature's `holeDiameter` instead.

## Limits

How each feature is cut is in [references/conventions.md](references/conventions.md). The skill leaves these undone or imperfect, and `build` warns about each one it meets:

- **The machining axis** must be one of the design's axes: the top setup looks down at the face `top` names, and the bottom setup at the opposite face.
- **Features it does not cut:**
  - holes whose axis does not run along Z;
  - holes closed at both ends, or that no tool in the library fits;
  - a round through hole too deep for its drill even from both sides (over 12.1 mm for the 3.175 mm drill), which no small end mill reaches either;
  - a gap between two walls narrower than the 1 mm end mill, which keeps its copper;
  - a gap exactly as wide as an end mill, where Fusion finds that end mill nothing to cut, so `generate` suppresses the pass and lists it under `adjusted`;
  - pockets with no room even for the 1 mm end mill's entry (0.55 mm round the centre), whose faces rule U1 then reports;
  - sloped faces on the bottom face with one setup, and chamfers there too.

  Sloped faces elsewhere are cut, but the ball's edge stays inside the outline cut's slot, so a strip of a slope that runs out to the outline, about as wide as the ball's radius times the sine of the slope, keeps the roughing's 0.2 mm.
- **Inside corners** finish at the radius of the smallest end mill that fits: R0.5 with the 1 mm end mill.
- **Burrs near walls:** the chamfering bit's body keeps it 1.59 mm, its radius, from a wall rising beside an edge, so the last 1.59 mm of an edge that runs into such a wall keep their burr.
- **Pockets open to the side:** a pass `build` cannot make is left out; tell the user where copper stays, as the simulated stock shows. In stock of the part's own size, `build` refuses a pocket open to a side the vise grips.
- **The stock:** stock of the part's own size needs a part whose outline is that rectangle, and stock that fits along one side a part longer than the jaws' 95.5 mm the other way, with straight sides where they grip. The tabs follow the largest outer loop of any level face, so a part wider than that, such as one whose widest part is a sloped wall, gets a warning.
- **What nothing checks but the simulation:** the stock against the machine's frame. The stock's X size runs along the machine's Y axis, which the bed moves on, so a cut near one end of a long bar moves its other end far out: end cuts 100 mm from a 300 mm bar's middle brought its far end into the frame (`Base+Stock` in the simulation).
  For the same 230 mm part, a bar reaching 10 mm past each end cleared the frame, and a bar reaching 0.2 mm past one end and 19.8 mm past the other did not.
  That second bar cleared it with the jaws moved 59.3 mm towards the 0.2 mm end (stock `jaws`).
- **Roughing with the 6 mm end mill:** the rule check reports three kinds of finding there by design, under E1, E4 and TB1 ([references/rules.md](references/rules.md)), and nothing but the simulation shows whether a hole drilled after the 6 mm end mill's block still starts on flat copper.
- **What nothing checks at all:** that the toolpaths stay within the machine's travel, since the machine model sets no limits on its axes; the review compares each setup's span with the travel by eye.

## Re-learning the conventions

`scripts/dump_cam.py` dumps every CAM setup of a Fusion project to JSON (one document per few seconds; call `dump` repeatedly until it prints `ALL DONE`).
Use it when the lab's practice changes, compare its output with [references/conventions.md](references/conventions.md), and update `carvera_cam.py` to match.
To rebuild the tool library, [assets/carvera-tools.json](assets/carvera-tools.json), run `python -I scripts/tool_library.py` outside Fusion; it fetches Makera's tool files again and remakes the drills from McMaster-Carr's table (see [references/conventions.md](references/conventions.md), "Machine, post and material").
When the lab's practice changes, update the thresholds at the top of `check_cam.py`, the evidence in [references/rules.md](references/rules.md) and the written review in [references/review.md](references/review.md) to match.
`scripts/make_test_part.py` builds test parts in new, unsaved documents, for testing changes: `make({})` a 30 × 20 × 4 mm part with one of each feature (`{"angled_notch": true}` adds a notch open to the side with slanted walls, `{"pocket_hole": true}` a hole through the top pocket's floor, and `{"side_slot": false}` leaves out the slot open to the side), `make_open_pockets({})` a 40 × 30 × 4 mm plate with three pockets open to the side, one with a wall 10° off the outline (`{"lip": true}` adds one whose wall meets the outline at 12° with a sliver of the part outside it, and `{"island": true}` a pin in another's floor), and `make_open_floor({})` a 30 × 20 × 3 mm plate whose top floor runs out to every side round a boss and a pin, to build in stock larger than the part.
