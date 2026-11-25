# SchusterLab Carvera CAM conventions

These are the conventions `carvera_cam.py` applies, and the full statement of each: the code's comments point here.
They come from the lab's own Fusion setups (about 40 setups and 530 operations in the project `2026-01-06_smpm-sample-package-6port`) and from the user's corrections since; the git log records why each one changed.

## Machine, post and material

| Item | Value | Where the generator gets it |
|---|---|---|
| Machine | Makera Carvera 3-axis Community Version, latest | [Carvera Community profiles](https://github.com/Carvera-Community/Carvera_Community_Profiles/tree/main/CAM_Post_Processors/Fusion360-profiles), `main` branch |
| Post processor | Makera Carvera Community Post (`Carvera.cps`), latest | the same folder |
| Tools | 133 tools to buy from Makera and McMaster-Carr | [`assets/carvera-tools.json`](../assets/carvera-tools.json), which `scripts/tool_library.py` builds from Makera's [tool files](https://github.com/Carvera-Community/Carvera_Community_Profiles/tree/main/CAM_Post_Processors/Fusion360-profiles/Tool%20Files) and McMaster-Carr's table of [expanded-shank carbide drill bits](https://www.mcmaster.com/products/drill-bits/expanded-shank-carbide-drill-bits~~/) (copied to [`assets/mcmaster-expanded-shank-carbide-drills.csv`](../assets/mcmaster-expanded-shank-carbide-drills.csv)) |

`build` downloads the machine and post again whenever they change upstream, and keeps them in `%LOCALAPPDATA%\carvera-cam\community`; without network it uses the copies there.
The community machine's 3D model links to a file in its author's Fusion account, which no one else can open, so `build` uploads the machine's `.f3d` once per upstream version to a Fusion project named `carvera-cam` in the user's hub and links the machine to that copy.
If the upload fails, the setups get the machine without its 3D model and `build` warns that simulation does not check the machine frame.

Before uploading the model, `build` changes its bed to hold the lab's fixture plate, as the lab's own machine model does (`_slab_model`): the wasteboard and its anchors are gone, the bed is 18 mm lower (z = −21.175 mm) for x < 342 mm, and a construction point `Point1` at (−15, −15, −21.175) mm marks the corner of that recess.

Every tool has one feed preset, **Copper** (C10100 oxygen-free copper, H02 half-hard temper).
Aluminum (6063-T5) runs the same programs at 200% feed and spindle override on the Carvera, so there is one set of toolpaths per part.
No coolant.

The library holds only the tools `build` assigns, so a user can buy them all:

| Tools | Source | Copper |
|---|---|---|
| Spiral O Metal end mills of 1, 1.5, 2, 2.5 and 3.175 mm, and the 6 × 17 mm one (DLC-coated, 6 mm shank) | Makera | 6000 rpm, 200 mm/min, plunge 200 mm/min (50 mm/min for the 6 mm end mill); stepdown 0.3 mm and ramp 300 mm/min for the 3.175 mm and 6 mm end mills, 0.2 mm and 200 mm/min for the smaller ones |
| Carvera thread mills, M2, M2.5, M3 and M4 | Makera | 10000 rpm and 0.1 mm stepover; the rest is Makera's own copper preset: M2 100, M2.5 150, M3 and M4 200 mm/min, stepping down one pitch |
| Chamfering bit, 1/8″ shank | Makera | 6000 rpm, 200 mm/min, 0.1 mm steps |
| 122 uncoated expanded-shank carbide drills, 0.152 to 3.175 mm (part numbers 2841A…) | McMaster-Carr | 10000 rpm, plunge 50 mm/min, retract 500 mm/min |

The settings are the ones SchusterLab's parts use (see [rules.md](rules.md) for the evidence); Makera's own copper presets run its end mills faster, at 12000 rpm and 300 mm/min.
A preset cannot hold the drilling cycle, so `build` sets it in each drill operation (see "Operation parameters").

Every drill has a 1/8″ (3.175 mm) shank for the Carvera's collet, whatever its diameter.
`tool_library.py` makes each drill from Makera's 1/8″ drill, with the catalogue's diameter, maximum drilling depth (as the flute length), overall length and point angle (130°, checked on product pages), and names it like `1.613*9.7mm Drill (No. 52)`.
The series also comes coated with TiN (6415N…) and TiAlN (2598N…), but every diameter comes uncoated, so the library holds only the uncoated drills.
For a hole, `build` takes the drill closest in diameter of those that fit: within −0.03 to +0.05 mm of the hole's diameter, with a flute at least 0.5 mm longer than the hole's depth. The 0.03 mm lets T1 (3.175 mm) drill a 3.2 mm clearance hole, instead of a small end mill boring it.
The lab's smallest drill was 0.7 mm, so for smaller drills the feed of 0.005 mm per revolution is untested.

To rebuild the library, for example after Makera changes its tool files, run `python -I scripts/tool_library.py` with plain Python.
It stops with an error if a tool it picks is no longer in Makera's files.

## Tool slots

The Carvera's automatic tool changer holds six tools.
T1, T2 and T3 are always the same three tools, and keep their numbers in a program that leaves one of them out.
Every other tool takes the next slot from T4 on, in the order the programs first use it, the top program's operations first, then the bottom's.
So a program never calls another tool by one of those three numbers, which the operator may keep loaded.

| Slot | Tool | Copper preset |
|---|---|---|
| T1 | 3.175 × 7.4 mm drill (McMaster 2841A98) | 10000 rpm, plunge 50 mm/min, retract 500 mm/min |
| T2 | Spiral O Metal 3.175 × 12 mm, one flute: roughing | 6000 rpm, 200 mm/min, ramp 300 mm/min, stepdown 0.3 mm |
| T3 | the same end mill, a second one: finishing | as T2 |
| T4 on, by first use | small end mills: Spiral O Metal 2.5, 2, 1.5 or 1 mm | 6000 rpm, 200 mm/min, stepdown 0.2 mm |
| | other drills: tap drills and plain holes (0.152–3.175 mm) | as T1 |
| | Carvera thread mills, M2 to M4 | 10000 rpm; M2 100 mm/min, M2.5 150 mm/min, M3 and M4 200 mm/min |
| | chamfering bit, 1/8″ shank | 6000 rpm, 200 mm/min |
| | Spiral O Metal 6 × 17 mm, for end cuts deeper than T2 reaches, and roughing with `rough: 6` | as T2, but plunge 50 mm/min |
| | ball end mills: Makera Metal 3.175 × 10 mm, or the 6 × 18 mm one with `ball: 6` | as T2 |

A tool with a 6 mm shank (the 6 mm end mill and the 6 mm ball end mill) does not fit the tool changer, so the operator puts it in by hand: it takes a slot from T7 up, after the tools that do fit, and each setup runs every such tool in one block, as early as the operations it follows allow, so that the operator is at the machine for the change. The run order counts a change to or from one as 100 changes (`MANUAL_CHANGE`).

With `rough: 6`, the 6 mm end mill roughs ahead of T2 (see "Roughing with the 6 mm end mill").

When the 1/8″-shank tools of both setups need more than the tool changer's six slots, the setups share slots (`_shared_slots`).
A tool both setups use keeps one slot for both.
The tools only the top setup uses take the slots after those, and the tools only the bottom setup uses take the same slots again, so the operator swaps them at the flip.
`build` lists each such slot under its warnings, with the tool it holds in each setup.

With the lab's operation order (see below), that usually puts the small end mills first, then the drills, the thread mills and the chamfering bit. A drill that pre-drills a hole a small end mill bores (step 3), or drills a hole that opens in a pocket floor (step 5), runs earlier and so takes its slot ahead of the small end mills.

T2 roughs every feature in steps; T3, a fresh tool of the same kind, then runs each roughing operation again at full depth in one pass, which cleans the walls. The rough pockets leave 0.2 mm on their floors, which T3's pass takes off.

## Roughing with the 6 mm end mill

With `rough: 6`, Makera's 6 × 17 mm Spiral O metal end mill clears most of the copper before T2 starts, and T2 then cuts only the corners it leaves.
The price is the collet: the 6 mm end mill needs a 6 mm collet, and every other tool needs the 3.175 mm one, so each setup has a change by hand to 6 mm and back.
On the 78 × 130 × 15.9 mm portaPLUTO midplate, cut from 200 × 152 mm stock with snip-off tabs (see "Holding tabs"), the top and bottom programs take 614 min together.

**The block.** All of a setup's operations with a 6 mm shank tool run in one block, as early as the run order allows (see "Run order"), so that the operator changes the collet once each way.
In the top setup the block runs in this order:

1. "Outline (6 mm)", from the stock's top down to the tab band. A pocket floor open to the side of the part then opens into the outline's slot before anything cuts it.
2. "Face", a 2D adaptive at a 3 mm optimal load, half the end mill's width. The face is under 1 mm deep, so the end mill takes a much wider cut than in the pockets. The midplate's top face took 92 min at the pockets' 0.6 mm, 47 min at 1.2 mm and 19 min at 3 mm, and T2 took 70 min.
3. "Pockets open (6 mm)", the floors open to the side.
4. "Pockets (6 mm)", the closed floors.
5. "Window through (6 mm)", the windows, through the part in one operation. Without a bottom setup the windows get a 6 mm pass per stage instead (see "The windows" below).

The slopes' rough clearing, and with `ball: 6` the ball end mill's passes, join the block in the setup that has the slopes.
The drills of holes that open on a step come right after the block (see "Operation order"), and then the 1/8″-shank tools.

**Entering.** The 6 mm end mill enters by a helix of its own, with no pre-drilled hole, so T1 drills no entry hole for a floor or window the 6 mm end mill cuts first.
Nor does T1 drill one where a floor's entry lies over a window or floor that the 6 mm end mill cuts first: the column there is already empty, and on the midplate the drill cut only air at a 2 mm floor's entry over a window.
The 3.175 mm end mill still enters at that point.
Its pocket passes start at the stock's top, even for a deeper floor.
A helix starts with a rapid down to 0.5 mm above the pass's top height.
Starting at a deeper floor's own top height, that rapid went into copper the pass for the floor above had not yet cut.

**The closed floors** are cleared by a 2D adaptive at a 0.6 mm optimal load, a tenth of the end mill's width, and up to 3 mm deep at a time.
Every adaptive of the 6 mm end mill steps down at most 3 mm, the floors open to the side and the slopes' rough clearing too.
At 12 mm a step the midplate's window took about three times as much copper per millimetre of travel as its floors open to the side did at 3 mm, and the lab judged even that 3 mm cut aggressive.
The 3 mm steps took the two programs from 469 min to 614 min.
Two of Fusion's defaults are changed:
- The minimum cutting radius is 0, not a tenth of the tool's width: the default left thin walls of copper standing in corners whose radius is close to the tool's, and the chamfering bit later ran into them.
- Open-pocket detection is off: with it on, Fusion took some edges for open and entered at rapid from outside them.

Each floor with only an outer loop is pocketed inside that loop, since Fusion's pocket selection runs the tool past an edge that drops into a deeper pocket.
A floor gets a 6 mm pass only where the end mill has its radius plus 1.5 mm of room round the floor's entry point, all the way up (`ROOM_6MM`): Fusion's adaptive left out a floor with 3.97 mm of room there, and cut one with 16.6 mm.
That room is 4.5 mm, and a window gets a 6 mm pass only if half its narrower side is at least that.

**Floors open to the side** are cleared by a 3D adaptive, after the outline cut.
It takes its stock from the operations before it, so it knows the outline cut's slot beside the opening and the copper beyond it, and it enters by a helix.
Its centre stays inside the floor's outline, so its edge goes 3 mm into the slot and cuts the corners where walls meet the opening.
Fusion's 2D adaptive took the slot for room, and went down into the copper beyond it at rapid.

**The windows.** With a bottom setup, the top setup's 6 mm end mill cuts each window through the part in one operation, 3 mm at a time, 0.5 mm past the part's bottom into the stock below it, which the bottom setup faces off.
It does so only where its 17 mm flute reaches that deep.
Otherwise, and with one setup, it cuts each stage of a window that T1 drills in stages (see "Entry holes"), with a 2D adaptive per stage.

**What T2 cuts after it.** T2's rough pockets become 2D adaptives too, at a 0.3 mm optimal load and up to 6 mm deep at a time, with the same minimum cutting radius and open-pocket settings.
They cut by rest machining, which in Fusion goes by an earlier tool's diameter, not by the stock the earlier operations left.
So they rest from a tool wider than the 6 mm end mill: 7.5 mm on the floors and 6.5 mm in the windows.
Resting from 6 mm, they treated some corners the 6 mm end mill had not reached as already cut, and left copper there.
A rest pass enters by a helix with no pre-drilled hole, since the 6 mm end mill has emptied the floor.
A window's rest pass retracts between corners (`keepToolDown` off): with the tool kept down, Fusion's links between corners made one such pass take 40 min.
The floors the 6 mm end mill could not enter get a pass of their own, "Pockets (whole)", a plain 2D pocket down T1's entry holes: an adaptive there once went down into copper at rapid.
When a 6 mm pass comes out empty, `generate` suppresses it, and its T2 pass cuts the feature whole, without rest machining.

**The slopes.** The 6 mm end mill takes the slopes' 3D adaptive clearing over from T2, at the pockets' load and stepdown, with Fusion's fine stepdowns 1 mm apart, so the ball end mill takes off terraces up to 1 mm high.
On the midplate's slope that took 24 min, against 162 min with T2's settings.

## Setups

The stock sets the machining strategy (`_strategy` in `carvera_cam.py`):

- **Window machining.** Stock larger than the part in both X and Y, by at least 6.175 mm on every side (`MIN_FRAME`, 3 mm of stock outside the 3.175 mm outline cut, which holds the part through its tabs and takes the vise's grip): an outline cut round the part leaves four tabs holding it, and a last program cuts them (see "Holding tabs").
- **Held by its sides.** Stock of the part's size along one side and longer along the other, for a part longer than the jaws' insert bars (95.5 mm, `FX_JAW_WIDTH`): the jaws grip the two fitting sides of the part itself, and the top setup first cuts the part's ends free through the whole stock ("Ends", a 2D contour along the outline between the gripped sides, run on straight past them 1 mm beyond the tool's edge, so it plunges and leaves in the air), then the rest. The jaws close along the setups' X axis, the design's Y, so stock that fits along the design's X has the part turned a quarter about Z (`_quarter_turn`), like the turned-over part (the Move feature `carvera-cam turn`). The sides must be straight over the jaws' width. There are no tabs, no outline cut and no entry hole: the facing enters at the middle of a part's end, in the end cut's groove.
  The end cut goes 0.5 mm past the stock's bottom. T2 cuts it where its 12 mm flute reaches that deep, and Makera's 6 × 17 mm Spiral O metal end mill where it does not, up to 16.5 mm of stock; `build` refuses thicker stock. The 6 mm end mill finishes the walls itself, in the same operation: Fusion's "Repeat Finishing Pass" (`nullPass`) runs its last pass along the walls a second time. Only the 3.175 mm end mill finishes with a second tool of its own, T3.
  Each run of the end cut starts and ends outside the stock, its tool's edge 1 mm clear of the stock's side, plus the stock's tolerance (stock `tol`). It enters and leaves straight out, square to the gripped side, which keeps the tool away from the jaws. An outline that leaves the side along a slanted line, such as a chamfered corner, runs on along that line instead. The tool then meets the stock's end wherever it is, however far the stock's length puts it off. A line within 30° of the side, or a run-on that would reach the jaws, falls back to the square run-on. An outline that leaves the side round an arc centred outside the stock, such as the step of squared stock, first runs on round that arc's circle, outside the stock, to where the circle is square to the side. Without that, the run-on would meet the arc turning towards the tool, and the tool would not reach the start of the arc.
  By default the part sits centred along the stock. The stock's `end`, such as `{"-Y": 0.2}`, sets the stock's end that far past one of the part's ends instead, and the WCS origin goes on that end of the stock. Any error in the stock's length then falls at its other end. Where the stock reaches past that end by less than the end mill's width, the end cut side-mills it, as for squared stock ("Squaring the stock"), in an operation of its own, "Ends side-milled", before the slotted "Ends".
  By default the jaws grip the stock's middle.
  The stock's `jaws`, such as `{"-Y": 59.3}`, moves the jaws' centre that far from the stock's middle towards one of the part's ends, for a part whose sides are straight only away from its middle.
  The jaws must stay on the stock, so the shift is at most half of the stock's length less the jaws' 95.5 mm.
  With two setups, the jaws grip the same stretch of the part in both.
  The quarter turn is anticlockwise seen from above by default; `quarter_turn: -90` turns the part clockwise instead.
  The two directions put opposite ends of the part at the machine's front, where a long bar's overhang goes.
- **Stock of the part's size.** Stock of the part's own X and Y size (within 0.01 mm) has no outline cut and no tabs, and the vise grips the part itself; the part's outline must be that rectangle. The facing enters beside the part, one tool radius out from the middle of its longest edge along Y, away from the jaws, where there is no stock to drill.
- **Two setups or one.** Two when the bottom face has features (a pocket floor facing down, or a hole open only at the bottom) or there is stock below the part to face off; else one, the top setup, with the part on the stock's bottom. Through holes and windows are cut from the top either way. With one setup the bottom face is not faced or deburred. `sides` overrides the choice.

Any other stock is refused.

**The vise.** No tool may enter the vise: neither the jaws beside the stock nor the ledge each jaw has under the stock along its gripped side, 1.9 mm wide, which a cut through the stock's bottom there would cut into. A part may be thinner than the jaws' grip if no tool reaches them. `build` tests each planned cut's footprint and depth against the modelled vise (`_planned_cuts`, `_vise_conflicts`) before it makes the setups, and stops with an error naming the cut; the check's rule X1 tests the G-code.

A face is faced only where there is stock above it.

The face with more features, pocket floors and blind holes, is machined first, as the top; through holes and windows count for neither face.
When the design's bottom face has more, `build` turns the design's body half a turn about its X axis in place, with a Move feature (`carvera-cam turn`) that the next build deletes; a body inside a component is copied into a `carvera-cam part` component instead, and the design's body hidden.

Both setups' X axis runs along the part's Y axis: the vise's jaws close along the Carvera's X axis and grip the stock's Y edges (see "Fixture"), so the part lies on the machine turned 90° from its design.
The top setup's X is the model's +Y; the bottom setup's is −Y.

**Top setup.**
The stock is a fixed box: commonly a 2″ × 150 mm bar 6.35 mm (0.25″) or 19 mm thick, or a 150 × 150 mm copper plate 6.2 mm thick.
The part sits centred in X, 10 mm from the back of the stock in Y (at the stock's edges for stock of its own size), and centred in the stock's thickness unless the user moves it; with one setup it sits on the stock's bottom.
The lab's parts sit at various heights in the stock; the height decides how much facing each program does, and so when the operator must come back to flip the stock.
The work coordinate system (WCS) origin is the stock box's `top 2` corner: the corner at the model's +X and +Y, which is the setup's +X and −Y.
Stock held by its sides and set off the part's end at the model's −X (stock `end`) has its origin at `top 4` instead, the corner at the model's −X and +Y.
The box's corners and sides follow the setup's axes, so the box is set as `stock y` long along the setup's X.

**Bottom setup**, when there is one.
The stock is turned over about the setup's X axis, the axis the jaws close along, so its back edge stays on the fixed jaw: Z flipped (`flipZ`) and X kept, stock from the previous setup, WCS origin at the stock box's `top 2` corner.

## Features

- A round wall is a hole when it goes all the way round at one of its ends, as one circular edge or as arcs where several faces meet that end, such as a hole whose bottom opens into sloped walls. A round wall that a slot opens all the way down is the slot's rounded end, and a round wall with something standing up from the floor inside it, such as a groove round a boss, is a pocket with an island.
- An island is any inner loop of a floor with a wall rising from it, such as a pad that a slot cuts through.
- An entry hole, a pocket's or a small end mill's, must leave the end mill room all the way up, past the walls of the pockets above that it passes through.

## Fixture

Each setup carries a model of the vise, so Fusion's simulation catches collisions with the vise and with the Carvera itself.
The lab's pattern is `2026-01-20_sample-puck-6port7x7` (project `2026-01-06_smpm-sample-package-6port`, folder `old-versions`).

- The lab's fixture design is `2026-01-18_slab-fixture-3-axis` (project `2026-01-18_slab-fixture`): Saunders Machine Works' [Carvera fixture plate](https://saundersmachineworks.com/products/makera-carvera-fixture-tooling-plate) (inch), a [Gen3 hobby mod vise](https://saundersmachineworks.com/products/modular-vise-system-hobby-gen3) (1/4″) with two [smooth insert bars](https://saundersmachineworks.com/products/smooth-jaw-insert-for-modular-vise), and the Carvera's 4th-axis module.
- The generator downloads those three Saunders STEP files and places them as that design does (`SMW_PLACEMENTS` in `carvera_cam.py`), so it needs no access to the lab's design. It leaves out the 4th-axis module, which Saunders does not publish, so simulation does not check it. It caches the files and the assembled fixture in `%LOCALAPPDATA%\carvera-cam\fixture`, and stops with an error if a changed Saunders model no longer puts the jaw faces where the lab's design has them.
- The jaws grip the stock's Y edges, 4.3 mm deep; the fixed jaw is on the back edge, the one the part is 10 mm from, and the adjustable jaw opens to the stock's Y size.
- The bottom setup has its own copy of the fixture, turned 180° about X with the part, gripping the stock left after the top program.
- Both setups list their copy as the setup's fixture and put it on the machine (Part Position): the fixture's point `Point1`, 2 mm inside the plate's corner and 1.27 mm above its bottom, goes on the machine's `Point1` (the Table Attach Point), so the machine's own geometry is checked too.
- A tool may come within 1 mm of the fixture, radially and axially (`FIXTURE_CLEARANCE`).
  Fusion's default of 5 mm left copper beside the bottom vise's insert bars on the portaPLUTO midplate: 1 mm on a pocket floor that runs out to the part's side, and up to 0.4 mm on a slope by a bar's end.
  At 1 mm the simulation found no collision with the vise.

The lab built this with a Manufacturing Model holding the stock, the part and two embedded copies of the fixture.
The generator works in the part's design instead, and adds the fixture's bodies to it as fixed geometry: an inserted copy of the fixture assembly comes in through the API with its jointed parts unsolved and scattered.

## Operation order

Top setup:

1. T1 drills the main entry hole through the stock, or in stages with the outline when the stock is deeper than T1 reaches (see "Entry holes").
2. T2 faces the stock top down to 0.2 mm above the part's top face and cuts the outline down to the tab band, both entering through the main entry hole.
3. T1 drills the other entry holes and pre-drills the holes the end mill will bore, each from where the end mill has left the stock: the corner-chain entries from the top of the tab band, the pocket and window entries and pre-drills from 0.2 mm above the face. A hole a small end mill bores (no drill matches it, and it is too narrow for the 3.175 mm end mill) is pre-drilled the same way, with the widest drill no wider than the hole less 0.03 mm, so the small end mill only bores it to size.
4. T2 roughs the pockets, bores, through windows, and the outline between the tabs down through the band.
   A hole whose rough bore would take more than two 0.3 mm passes off its wall (wider than 4.375 mm) is pocketed instead of bored, entering down the hole T1 pre-drilled at its centre: a rough 2D pocket here, a finishing one in step 9. A pocket cuts such a hole about four times faster than a bore.
   A closed pocket with no room for the 3.175 mm end mill's entry hole is roughed by a small end mill, the largest that fits of those the part uses (step 6): it drills an entry hole as wide as the end mill at the point farthest from the pocket's walls, with the drill's point going below the floor until its cone is half the end mill wide there (`Small pocket entry holes 1`), then pockets it in step 5 (`Small pockets 1`). The drill is one the part already drills holes with, if one is up to 0.1 mm narrower than the end mill, else the library drill closest to the end mill's width, not wider.
   A floor no deeper than the 0.2 mm the rough pocket leaves on it gets no rough pocket, which would mill air; its finishing pass cuts it.
5. T3 finishes the features of steps 2 and 4, except the face and the plain bores (step 9), in single full-depth passes. The pockets are finished with a 2D pocket at the floor, which takes off the 0.2 mm the roughing left there. The windows have no floor, so they are finished with a 2D contour along their walls.
   Small end mills cut the slots the 3.175 mm end mill cannot enter and the pockets beyond them (see "Slots") before the finishing pockets, which clean up the burrs they leave on the walls and floors round them.
   The small end mill pockets a pocket too narrow for the 3.175 mm end mill's entry in one operation, to the floor, after the drills below and before the finishing pockets: only the 3.175 mm end mill takes a finishing pass.
   The holes that open in a pocket floor (plain holes and tap drills) are drilled just before the finishing pocket, from 0.2 mm above the hole top, on the allowance the rough pocket left there, so that the finishing pocket cleans up the burrs the drills leave on the floor.
6. Small end mills clear the pocket and window corners the 3.175 mm end mill cannot reach (rest machining, plunge entry), then bore the holes too narrow for it (one bore per hole size, 0.2 mm stepover, two stepovers, no finishing pass). A floor inside a shelf's opening has walls only up to that shelf, so its corner cut starts at the shelf's floor: above it, the shelf's pocket has cleared everything, corners included (`Pocket corners 1 from 0.7 mm`). The part uses as few small end mills as it can: `build` collects, for every cut a small end mill makes (the slots, the pockets too narrow for the 3.175 mm end mill's entry, the corners and the small bores), the end mills that fit it and reach its depth, picks the fewest that serve every cut, and gives each cut the largest of those that fits it. A slot's end mill is as wide as the slot. A pocket a small end mill pockets whole needs no corner pass of its own when that end mill fits its corners.
7. Drills cut the other plain holes and tap drills.
8. Thread mills cut the threads.
9. T3 finishes the plain bores, and the pocketed holes with a single-depth 2D pocket (`Hole pocket 7.00 (finish)`), after the drills and thread mills, so that the finishing pass cleans up the burrs they leave on the bores' floors and edges. Holes bored to a tap size keep their finishing pass in step 5, before the thread mill, which needs the hole at its final size.
10. T3 finishes the face, taking off the last 0.2 mm in one pass.
11. Sloped faces other than the chamfers, facing this setup (see "Sloped faces").
12. The chamfering bit deburrs, in three operations. Once every toolpath is valid, `generate` leaves out of each deburr the edges along which the bit's body would run into copper the earlier cuts leave (rule DB4), splitting the chains there, and suppresses a deburr left with nothing to cut; those edges keep their burrs, and `generate` lists them under `adjusted`:
    - "Deburr": the edges of the top face, with those of any other face level with it, such as an island's top.
    - "Deburr pocket floors": the edges where walls fall away from each pocket floor, at the part's sides, into a deeper pocket, and round a hole or window through the floor. `build` works out the bit's tip offset for each floor from the part round its edges: rays cast from three points along each edge find the nearest copper above and below the floor, and of the offsets from 0.1 mm to the most the floors, holes and tabs below allow, it takes the deepest at which the bit, in the cut and in its leads, which take it 0.32 mm farther out over the drop, keeps 0.1 mm off the part at the most of those points; in window machining it also keeps 0.1 mm inside the outline cut's groove, one end mill wide, since the stock beyond it is copper too. A hole's rim that the bit clears at no offset, as where a wall rises too near the rim for the bit's body, is left out, and `build` warns about it. A deeper point takes the bit's axis farther out over the drop and lowers the cone's top, so the bit clears walls rising beside the edge better, but comes nearer the far side of a narrow drop, such as a groove. The cone's top stays 0.1 mm above the floor, where the bit's body would rub it (rule DB3), and in a hole the offset stays 0.21 mm under the hole's radius, where Fusion's leads would meet the far side.
    - "Deburr counterbores": the edge of each hole that goes on down from a counterbore's floor, which the face's deburr does not reach; the point goes down the hole below, 0.5 mm past the chamfer, or less above a blind hole's bottom.

A hole that opens in a pocket floor is pre-drilled once the floor is roughed, and each such hole that the 3.175 mm end mill pockets or bores is pre-drilled just before its own rough cut, the shallowest first: a hole under another one, such as a hole under a counterbore, starts at that one's floor, so that one is cut first.

**Run order.** The steps above give each setup's operations in an order that works; `build` then runs them in the order that needs the fewest tool changes, keeping each operation after every one before it that cuts where it does.
Where an operation cuts is its footprint in XY: a pocket's floor, out to its outer loop, holes and islands too; a hole; a drill point, a tool radius round it; a contour, a tool diameter round its curves, or a radius round a path for the tool's centre; the outline cut, a tool diameter outside the outline.
Two operations whose footprints overlap keep their order, so a pocket's entry hole stays before the pocket, a drill in a floor before the floor's finishing pass, and a rest pass after the cuts it follows.
A face, an end cut and the chamfering bit's operations keep their places among all the others: a face sets the height the next operations start at, and the chamfers and deburrs come last.
While an operation for the tool in the spindle can run, the next one does; which tool comes next is searched for every way, for the fewest changes in all.

The bottom setup repeats steps 2–12 for the bottom-side features, with no corner chains, and with no main entry hole of its own when the top setup's goes through the stock; its outline stops at the bottom of the tab band.
With stock of the part's size, or stock that holds the part by its sides, there is no main entry hole, outline, tab entry hole or outline between tabs, in either setup. A part held by its sides gets the end cut, rough, as the top setup's first operation, and its finishing pass with the other T3 passes; an end cut by the 6 mm end mill repeats its last pass instead, within the one operation.

A drill only cuts what the end mill cannot cut first: the main entry hole is drilled from the stock top because the first end mill cut enters through it, and every other hole waits until the end mill has cleared the stock above it.
This saves wear on the drills.

A drill never starts on copper that is not flat, since it would walk.
So a hole that opens on a step, such as one on a pocket's edge, half on the face and half on the floor, is drilled before any cut round it, while the copper there is flat.
The drill runs at the last moment the copper round the hole is still flat, when it is as low as it gets, so the drill cuts no more than it must:
- with `rough: 6`, just after the 6 mm end mill's block, so that the operator changes the collet from 6 mm to 3.175 mm once, for the drill and T2 alike;
- otherwise, just after the face.

A drill whose holes all open in a full circle on one level face keeps its place in the steps above.
When one of a drill's holes opens on a step, the drill moves with all its holes, so its tool is changed in once.
On the portaPLUTO midplate an M3 hole sits in a corner of a 2 mm pocket that the 6 mm end mill cannot reach, so the copper round it is still flat after the 6 mm block; T2's rest pass, which cuts that corner, runs after the drill.
`build` does not check that the 6 mm end mill leaves such a hole's copper flat, so look at it in the simulation.
A hole that opens on a step lying wholly below the face, inside a pocket, is not moved; `build` warns about it instead.

A boss standing in a deeper pocket's floor is not pocketed inside its own outline. Pocketed that way, each of its rounded corners tighter than the end mill kept copper from the boss's top up to the face.
Instead, "Pockets to <depth>" pockets the deeper pocket inside its outer loop down to the boss's top, and the deeper pocket's own pass then mills round the boss.

The face is finished last because facing raises fewer burrs than side milling and thread milling, so the last cut across the face removes the burrs the earlier cuts left on it.
The generator keeps track of the stock's highest point in each setup, which is where the latest facing pocket left the stock: the stock top until the rough face, 0.2 mm above the face until the finishing face, and the face after it.
Every operation that would start at the face or above it starts at that point instead, so its first pass cuts the stock that is there and no air above it:
- the outline, pockets, bores, windows, pocket corners, entry holes and the finishing face take their top height from the face's patch (`from point`), 0.2 mm above it until the finishing face;
- drills, bores and thread mills that start at the hole top start 0.2 mm above it until the finishing face.
Operations that start below the face keep their own top heights: the cuts round the tabs, the deeper stages of a staged cut, and the rough pockets and corner cuts of a region inside a shelf's opening, which start at that shelf's floor.

Every top and bottom height is taken from geometry, not computed from the stock top: the stock top, the face patches, the tab bodies' faces, the pocket floors, a window's top face, the part's far face, or the hole top.
An offset from that geometry is one of the lab's fixed numbers: the 0.2 mm the rough face leaves, the 0.5 mm a drill or cut goes past a face it breaks through, or a thread's offset from threads.toml.
Two offsets are worked out from the drill instead: a pocket entry hole goes below its floor by the depth of T1's cone the end mill needs (0.37 mm), and a counterbore's pre-drill goes below the counterbore's floor until its cone meets the lower hole's edge (see the Drill row of "Operation parameters").
The one exception to both is a cut deeper than T1 reaches, which goes down in stages; the stage depths come from the drill's reach and have no geometry.

## Squaring the stock

Sawn stock has rough, out-of-square sides, so after flipping it the operator has no edge to indicate to.
`square` cuts the stock's four corners square and to size first, in one setup, as the lab does by hand (`150x150x6.23mm` in project `2026-01-06_smpm-sample-package-6port`).
The squared stock is then held, flipped and indicated by those corners for the part's own programs.

The vise clamps the two short edges or the two long ones, as the user chooses (`clamp`); the other two edges are the ends.
The end cut machines the two ends to size along their whole length, round the corners, and onto the gripped sides for 10 mm from each corner (`SQUARE_NOTCH`), where it cuts them to size too.
The middle of each gripped side stays as sawn, for the jaws, and must be longer than the jaws are wide.
From the cut stretch the side steps out to the raw side round a concave arc 0.5 mm larger than the end mill's radius, so that the end mill cuts all of it.
The corners' upright edges get 0.5 mm chamfers, as in the lab's design.

`square` models this as a body, at the stock's nominal size where it stays raw, and builds it as stock held by its sides, so the end cut, the vise check and the end mill's choice are those of "Setups".
Every side must lose some copper even when the stock is as small as its tolerance allows, so the squared size must be under the stock's nominal size less its tolerance.
The end cut side-mills: it cuts the whole depth in each pass, outermost first, the passes 0.3 mm apart (`SIDE_STEPOVER`), as many as the most copper a side may lose, with the stock as large as its tolerance allows.
Each pass plunges at its start, at the 6 mm end mill's plunge feed, instead of running in from beside the stock and entering it sideways at the cutting feed at full depth.
That plunge feed is 50 mm/min, 0.0083 mm per revolution at 6000 rpm, which is the chip load of Makera's own copper preset for the bit (100 mm/min at 12000 rpm).
It starts where the step's arc, run on round its circle, is square to the clamped edge, outside the part and clear of the jaws.
The outer passes plunge in the air; each later one plunges into the 0.3 mm strip the pass before it left, or 0.5 mm at the step's arc, which rule E4 reports.
Stepping down from the top instead wears the end mill only near its tip, and takes several times as long: 145 min against 18 min for 202 × 155 × 15.9 mm stock, both without the repeated finishing pass.
A side may lose at most the end mill's width, since the cut has stock on one side only.
The edges are not deburred unless `chamfer` is set, since the lab's own squaring has no deburr; rule DB1 then reports them.

The program assumes the stock's nominal size, centred on the part along the jaws.
On the machine, place the origin along the jaws half the stock's nominal length from the middle of its measured length, not on its end, so that each end loses the same copper.
Across the jaws the stock lies against the fixed jaw, and its front side, wherever its tolerance puts it, still loses copper.

## Sloped faces

A face neither level nor upright that the chamfering bit does not cut (a chamfer at another angle than 45°, or wider than 1.4375 mm) is cut in two operations, after the finishing passes and before the deburrs:

- "Slopes (rough)": a 3D adaptive clearing with T2, the 3.175 mm end mill (with `rough: 6`, the 6 mm end mill at its own settings), bounded by the slopes' outer loops, the tool's edge allowed out to the loop and its centre past it, leaving 0.2 mm, with a 0.5 mm optimal load and a 1 mm maximum stepdown.
- "Slopes": parallel passes of the ball end mill (`ball`: Makera Metal - 3.175*10mm, 0.2 mm apart, by default; Makera Ball Endmill Metal - 6*18mm, 0.35 mm apart, with `ball: 6`), leaving scallops about 3 and 5 µm high.
  The passes are bounded by where the ball touches the slopes, not by its centre (Fusion's "Contact Point Boundary"), with no offset.
  The ball then cuts each slope right out to its edges and never runs past them, so where a slope runs out to the outline it does not cut the tabs or the stock beyond.

`ball_stepover` sets the passes' spacing, up to half the ball's width: wider passes take less time and leave higher scallops, and `build` warns with their height.
On the portaPLUTO midplate's 885 mm² slope, the 6 mm ball at 0.85 mm leaves scallops about 30 µm high.

The ball end mills take the Spiral O end mills' Copper rule: 6000 rpm, 200 mm/min.

## Entry holes

The 3.175 mm end mill never ramps or plunges into solid metal; only the 6 mm end mill helixes in (see "Roughing with the 6 mm end mill").
It enters every cut through a hole the T1 drill (3.175 mm, the end mill's diameter) makes first, at points kept in a sketch:

- **The main entry**, just outside the outline at the edge of a tab, one tool radius out, so the end mill's centre sits on the outline's toolpath. T1 drills it through the whole stock with 0.5 mm breakthrough. Both facing pockets and both outline contours enter there.
- **One entry per corner chain** (the outline between two tabs; see "Holding tabs"), at the same offset from the start of the chain, drilled through the tab band from its top, which the outline cut has already reached there.
- **One entry per pocket**, at the pocket's centre (the centre of its floor's outline, else its centroid) where the end mill has room there clear of the walls rising from the floor, a deeper pocket, hole or window in the floor counting as open; else at the point of the pocket farthest from its walls. It is drilled from 0.2 mm above the face until the drill's cone is half the end mill wide at the pocket floor: the end mill enters copper only down a hole at least half its width, the cone included (rule TH4), and going no deeper leaves the smallest dimple, 1.59 mm across and 0.37 mm deep for T1's 130° point; `build` warns about each one. A stage of the drill's reach above the floor takes the tip through. A pocket toolpath enters there only if the end mill has 0.05 mm of room all round, five times the pocket's tolerance; with less, Fusion refuses the entry. A closed pocket with less room, but wide enough for the end mill, still gets the entry hole, and a 2D contour along its wall cuts it instead, entering through the hole (`build` warns about it). A closed pocket with a hole in its floor at least half the end mill wide, with that room round the hole's centre, has its entry hole there instead, drilled by T1, as wide as the end mill, through the pocket's copper and on below the floor down the hole until the drill's cone meets the hole's edge (the hole's radius / tan 65°, 0.51 mm for a 2.2 mm hole, or a blind hole's depth if less): the cone is the hole's width at the floor, at least half the end mill's, and it leaves no dimple; of several such holes, it takes the one with the most room. A shelf, a floor that steps down into a deeper pocket inside it, is pocketed with that deeper pocket as one region (the opening just above the shelf), entered at the region's centre, chosen the same way, and drilled to the shelf's depth. The rough pocket of a region inside a shallower one starts at that one's rough floor, 0.2 mm above its shelf, as the window's does: the end mill has cleared the region down to there, and from the top it would mill air. The rough pocket is then one operation per such starting height (`Pockets from 0.9 mm`). The finishing pocket cuts such a shelf region on its own (`Pockets (finish) at 0.7 mm`), with stock contours that leave out the deeper regions inside it: they are roughed below its floor by then, and the tool runs over them only as far as its radius, to reach the shelf's edge.
A shelf the end mill could reach from the region's entry only through a gap narrower than itself, such as a pad joined to a window by a channel, is pocketed on its own when it has room for an entry hole of its own: it gets one like any pocket's, at its centre, and the rough and finishing pockets both enter there. A shelf with no such room gets no hole of its own; the slot's small end mill comes in through the slot (see "Slots").
- **One entry per through window**, at its centre, drilled from 0.2 mm above the face through the part, 0.5 mm past its bottom, with the drill tip through. A pocket mills the window, entering there, from the floor of the deepest shelf region over it (that region's pocket has already cleared the window's footprint down to it) through the part. A pocket entry, on either face, that lands on a window's hole uses that hole and is not drilled. A window with too little room at its centre and elsewhere for a pocket to enter, but wider than the end mill, gets its hole on the path of a 2D contour that cuts it instead.

**Slots.** A straight slot as wide as a small end mill (within 0.02 mm), too narrow for the 3.175 mm end mill, open at one end where its floor drops into a deeper cut and closed at the other, is cut along its centreline by that end mill: a 2D contour with the tool centre on a line in the layout sketch, from 0.3 mm past the open end, in stock the deeper cut has cleared, to the centre of the closed end's round, in 0.2 mm steps down to the slot floor.
A shallower pocket the closed end reaches into is then milled by the same end mill, without rest machining, entering at the slot's end, which the slot has cut deeper than the pocket's floor.
- **A pocket open to the side** gets no hole, and is cut by 2D contour passes along its walls instead of a pocket, each pass starting and ending on the outline cut's path, where the outline cut has already cleared the stock. A pass along a ledge that also opens into a through window starts on the outline cut's path and ends a tool radius inside the window, in copper the window's pocket removes. Fusion picks where a pocket enters an open pocket, whatever the ramp type or lead-in, and there the tool's edge plunges into stock nothing has cut. A floor with islands has its passes run round the islands standing on it, with any runs of walls drawn as islands too, closed round the outside of the part, and so does a floor where a pass along its walls would cut into the part: each island's loop cut back where it meets another's so that the two join and no passes cross, and a pass that never reaches the outline cut's path is entered from a pass farther out: the tool cuts that pass, follows a short line into the closed one, goes round it and leads on into the next one in, all in one chain from the outline cut's path, since Fusion orders the chains of a contour as it likes. Only a closed pass that no line reaches without crossing another pass, such as the second of two islands that one pass goes round, enters through a pocket entry hole drilled at its start. Where every pass closes round the islands short of the outline cut's path, the passes go on farther out until one reaches it. Openings in the floor that other tools cut are patched: an island some of whose walls fall away, such as a pad that a slot cuts through, is the island's loop with a straight line across each opening, so that the passes run over the slot and the hole at its end instead of round them; and a closed floor at the same height as a floor open to the side, separated from it only by an opening the 3.175 mm end mill cannot enter, such as a groove a small end mill cuts, is cut as one floor with it, by its passes, with no entry hole of its own. `build` cuts them; the roughing passes leave 0.2 mm on the floor, and the finishing passes take it off.

The pockets use the `predrill` ramp with these points as their predrill positions; the outline contours use the main entry as their entry position, and the window and narrow-pocket contours their own entries.

T1 drills at most 6.9 mm (its 7.4 mm flute less 0.5 mm) into the material it starts in.
A hole deeper than that goes down in stages with the cut that enters through it, as the lab does by hand (`eccosorb-clamp-6port`, Setup1): T1 drills as deep as it reaches, the end mill cuts down to there, T1 drills on from the milled floor, and so on.
- The main entry and the outline's rough cut go down together; if T1 still cannot get through the stock once the outline reaches the tab band, the bottom setup drills its own main entry, staged with its outline.
- The pocket entries and the pockets' rough cuts go down together in bands of 6.9 mm from the face; a pocket whose floor lies in a band is cut to its floor there.
- A bore or a pocketed hole deeper than 6.9 mm, an M4 tap hole's included, is pre-drilled and roughed in stages at the hole.

The finishing passes still cut each feature in one pass to full depth.

## Holding tabs

In window machining, the part stays attached to the stock by four bridges ("tabs") until a separate program cuts them, or by eight on a part whose longer side is 100 mm or more (`TABS_8_FROM`; `tabs` sets the number).
With `rough: 6` there is no tab program: the 6 mm end mill's outline leaves Fusion's own tabs, usually snip-off tabs (see "Snip-off tabs" below).
They sit on straight or arc edges of the outline, one at the middle of each, 5 mm wide along the outline: of the sets of four edges spread most evenly round the outline (their middles' spacing within a tenth of a quarter of the outline's length counts as even), the one with the longest edges. The four longest edges alone can all lie on one side, as on an octagon whose sides are about the same length.
No tab sits beside a sloped face where the part has enough other edges: on the portaPLUTO midplate the slope's passes cut 2.5 mm into a tab on the corner the slope runs out at.
The tab band is 1 mm thick (0.4 × the part's thickness for parts under 2.5 mm) and is centred on the plane halfway between the part's top and bottom.
With one setup the band sits on the part's bottom face instead, since the top setup cuts everything, the tabs included.
A pocket open to the side of the part is reached sideways at its own depth, from the outline cut beside it, which goes down only to the band, so the band moves to the nearest height clear of every such opening (with one setup, the lowest). Where no height is clear of them all, it needs to be clear only of the openings that come within an end mill's width of a tab.

- The top setup's outline cuts from the faced stock down to the top of the band.
- The **outline between tabs** (four corner chains, each running from one tab to the next) then cuts from the top of the band to its overlap below its bottom: 0.5 mm, or 0.2 × the part's thickness for parts under 2.5 mm.
- The bottom setup's outline cuts from the bottom face up to the bottom of the band.
- `<part>_tabs`, the last program, cuts each tab span through the band and the same overlap past it, in 0.2 mm steps, and frees the part.

With one setup there is no bottom outline: the outline between tabs and the tab cut both run from the top of the band, on the part's bottom face, to the overlap below the stock's bottom, and the tab cut is the top setup's last operation.

Each tab span is 5 mm along the outline, so the bridge left after the end mill's radius on each side is about 1.8 mm wide.
The corner chains and tab spans are curves in the `carvera-cam` sketch; the generator orients each chain so a left-compensated tool stays outside the part in both setups.

`build` models the tabs as bodies in a `carvera-cam tabs` component: each is the strip of stock the outline cut leaves under a tab, one end mill wide outward from the outline and as thick as the band, with concave ends where the cut between the tabs stops (an arc of the end mill's radius, around the tab entry hole).
The heights above are set from the first tab's top and bottom faces (Fusion's "Selection" height), with 0.5 mm offsets past the band: the top setup's outline stops at the tab's top face, the bottom setup's at its bottom face, and the tab entry holes, the outline between tabs and the tab cut run between the two.
Fusion reads such a height when it is set, not when the tabs change: to move the tabs, run `build` again with a new `tab_z` or `tab_width`.

### Snip-off tabs

With `rough: 6`, two setups, an outline cut and at least 0.3 mm of stock below the part, the tabs stay in the stock below the part, and the operator snips them.
The bottom setup then clamps the part alone and faces their stubs off with the rest of that stock.
There is no `_tabs` program and no hot glue.
With `snip_tabs: false`, or without those conditions, the 6 mm end mill's outline leaves Fusion's tabs in the tab band instead, and the operator cuts them by hand after the bottom program.

The top setup cuts the outline twice with the 6 mm end mill, both times as a 2D contour that ramps down along the outline at 0.6 mm a lap:
- "Outline (6 mm)" runs first, from the stock's top down to the top of the tab band.
- "Outline through (6 mm)" runs last, from the band down through the stock to the stock's bottom face. It leaves Fusion's own tabs (the contour's tab feature) at the tabs' centres, as tall as the stock below the part. Running last keeps the part held by the whole stock below it through every other cut of the top setup.

The 6 mm end mill cuts the outline through because the 3.175 mm end mill's 12 mm flute does not reach through 15.9 mm stock.
The 0.6 mm a lap is twice the preset's stepdown: a contour ramps a whole lap down to each depth and then cuts a lap there, and at 0.3 mm the two contours took 215 min on the midplate.

The outline's inside corners tighter than the 6 mm end mill's radius, such as the midplate notch's R1.6 corners, get "Outline corners": T2's 2D contour by rest machining from 6.5 mm, retracting between corners.
Each setup's "Outline corners" runs just before its first deburr. Run after it, as it once did in the top setup, it left the deburr chamfering those corners while they still had the 6 mm end mill's radius, not the design's.
The top setup's goes down to the tab band, where "Outline (6 mm)" has opened the slot by then, and no deeper than T2's flute reaches, less 0.5 mm.
The bottom setup's cuts the rest, 0.5 mm into what the top cut; `build` warns if that is deeper than T2's flute reaches.

After the top program, the operator snips the tabs and takes the part out of the stock.
For the bottom program the vise grips the part by its two faces square to the design's X axis, its long sides on the midplate (`_vise_matrices_x` places the modelled vise there), and the operator sets the origin on the part's corner.
`build` prints these steps among its warnings, as a reminder for the operator.

The bottom setup's stock is the part as the top setup left it, which `bottom_stock` takes from the top setup's simulation (see simulation.md, "Snip-off tabs").

A window the 6 mm end mill has no room for is milled by T2 half from each side, split where T2's flute stops reaching from the top (`split_windows`), since T2 does not reach through the part either.

`check_cam.py` does not know snip-off tabs yet, and reports them under rules TB1 and E4 (rules.md, "Where the rules come from").

## Operation parameters

Feeds, speeds and stepdowns come from the tool preset; the operations set only the following.

Every operation, drills included, has its feed height 1 mm above its top height, where the stock it starts on is, and a ramp clearance height of 0.5 mm, so that Fusion does not raise the feed height. With Fusion's default of 5 mm, each entry would feed 5 mm through air at the plunge feed, about 6 s a drilled hole.

| Operation | Parameters |
|---|---|
| 2D pocket | tolerance 0.01 mm (at the lab's 0.1 mm, Fusion refuses an entry hole with less than about 0.5 mm of room round the end mill), stepover 0.6 × tool diameter, compensation left, no stock to leave, `predrill` ramp at the entry holes; floors selected as pocket faces, shelves as the closed opening above them (one counter-clockwise chain per opening); the rough facing pocket starts at the stock top, the finishing one 0.2 mm above the face, and the roughing pass leaves 0.2 mm on the face (axial stock to leave 0.2 mm, radial 0). The rough pockets leave 0.2 mm on their floors in the same way, and the finishing pocket takes it off. It selects a planar patch filling the part's outline at that face (`carvera-cam faces` component), not the face itself: a pocket on the face goes round the face's openings and leaves the stock above them uncut, while the patch has no holes and, taken from the larger of the top and bottom outlines, also covers a pocket open to the side. The patch reaches 3.23 mm past the outline: the end mill's diameter, plus the 0.05 mm of room Fusion wants round the main entry hole, which is the outline cut's and sits one radius outside the outline. The pocket selects the patch's outer edge, not the patch: a selected face has nothing walling it in, so Fusion takes it for an open pocket and runs the tool past its edge, so the face also clears the stock the outline cut comes down through, one end mill wide outside the part. The finishing face selects a second patch that stops at the outline, since by then the outline cut has cleared the stock past it. It selects that patch as a pocket face, so the tool may run past the outline, and it enters at the main entry hole like the rough face. No 3.175 mm end mill's pocket helixes or ramps into copper: each enters at a pre-drilled hole |
| 2D adaptive (`rough: 6`) | the 6 mm end mill's: 0.6 mm optimal load (3 mm on the face), up to 3 mm deep at a time, helix ramp, no pre-drilled hole; T2's after it: 0.3 mm optimal load, up to 6 mm deep, `predrill` ramp, or a helix on a rest pass; both with minimum cutting radius 0 and open-pocket detection off (see "Roughing with the 6 mm end mill") |
| 2D contour | tolerance 0.01 mm, compensation left, two finishing stepovers, no ramp, no stock to leave; a closed contour enters at its entry hole. A contour along a path sketched for the tool's centre (a slot's centreline, a pass in a pocket open to the side) has compensation off |
| Drill | chip breaking - partial retract cycle, 0.1 mm pecking depth, 1 mm accumulated pecking depth, 0.1 mm chip break; through holes break through 0.5 mm with the drill tip past the bottom; blind holes are drilled with the tip through the bottom too, so they are full diameter to it, and the point goes its length deeper. `build` warns about each blind hole with no modelled point, or one whose modelled point angle differs from the drill's, and asks for the point to be modelled; a hole whose modelled point matches the drill (within 0.5°) raises no warning. A blind hole's pre-drill for the 3.175 mm end mill, which bores or pockets it, goes 0.37 mm below its floor, until the drill's cone is half the end mill wide there, as a pocket's entry hole does: the end mill plunges to the floor, and enters copper only down a hole at least half its width (rule TH4); that leaves a dimple 1.59 mm across in the floor, which `build` warns about. The exception is a narrower hole below it (a counterbore): there the point goes on down until the drill's cone meets the floor at the lower hole's edge (0.51 mm below the floor over a 2.2 mm hole), or the bottom of a blind lower hole if that comes first, and the tip goes through when the lower hole is as wide as the drill. The pre-drill is then as wide as it can be without marking the floor |
| Bore | a hole whose rough bore would take more than two 0.3 mm passes is pocketed instead, rough and finish (Operation order, steps 4 and 9), unless it has no flat face round its rim, or a blind one no flat bottom, for the pocket to select; climb, tolerance 0.01 mm, the rough bore at stepover 0.3 mm with enough passes to reach the wall, the finishing bore one pass at the wall (multiple passes off); through holes go 0.5 mm past the bottom; in a blind hole the rough bore stops 0.2 mm above the floor (a bore has no axial stock to leave, so its bottom height is raised) and the finishing bore takes it off; a rough bore of a hole that opens in a pocket or counterbore floor starts 0.2 mm above the hole top, on the floor the rough cut left, so that its entries never plunge through that allowance; a hole too narrow for the 3.175 mm end mill is bored by a small end mill at stepover 0.2 mm, two stepovers, with no finishing bore (Operation order, step 6) |
| Thread | per thread size, from [threads.toml](threads.toml); the top offset there is from the finished face, and 0.2 mm is added while the face still carries its finishing allowance. The thread mill never goes deeper than the hole it threads. A through hole is drilled 0.5 mm past its bottom, and the thread mill goes 0.3 mm past it. A blind hole ends at its bottom, so there the thread mill stops at the bottom. It enters along a flat lead, because a helical lead starts below the bottom height |
| 2D chamfer | the face's edges, but not the edges on the stock's own sides where the stock fits the part and the face is not faced: no tool cuts those, so they have no burrs (the face's inner loops, and its outline as open chains between those sides), and of another face level with it or a pocket floor, the edges where walls fall away from it, a whole loop as the face's contour and the stretches between rising walls as open chains; 0.1 mm chamfer width, 0.1 mm clearance, lead-in and lead-out; for a pocket floor's edges the tip offset is worked out as Operation order, step 11, says, and for the face's it is 0.5 mm, less where the bit's point would come within 0.1 mm of the shallowest pocket floor or blind hole bottom below the edges' face, or of the tabs, which still stand in the outline cut (never below 0.1 mm). Fusion leaves out every edge where the point would go below a floor, so with a 0.5 mm offset the bit skips a pocket 0.6 mm deep or less. `build` warns when even a 0.1 mm offset brings the point to within 0.02 mm of a floor or the tabs |
| 2D chamfer of a modelled chamfer | the design's 45° chamfers and countersinks, by their faces, with chamfer width and clearance 0, so that Fusion takes the slope from the model, and the point as far below the chamfer as the floors and tabs below and the bit's reach allow, up to 0.5 mm; it runs before the deburr, which leaves those chamfers' edges out. Before it, passes 0.2 mm deeper each (`CHAMFER_STEPDOWN`) cut the chamfer a layer at a time: Fusion ignores stock to leave on a modelled chamfer, so these passes are 2D chamfers of the chamfer's sharp edge, sketched at the level face's height, at widths 0.2 mm, 0.4 mm, …, on the same path as the last pass |

## Tapped holes

Lab parts model a tapped hole with Fusion's Hole command, Tapped type, threads not modeled: a plain hole at the minor diameter that carries the thread data.
The lab pre-drills it slightly oversize and thread-mills it; M4 has no matching drill, so it is drilled at 3.175 mm and bored to size with the end mill first.

[threads.toml](threads.toml) holds the recipe for M2, M2.5, M3 and M4: the modelled hole, the drill, the thread mill, the pitch diameter offset, the stepover and the depths, with the parts each value came from.
The generator reads it on every build, so a change there changes the next build.

## NC programs

Each part gets one program per setup, plus one for the tabs in window machining, all posted with the Carvera Community post as `.cnc` files.
Each program's name, and its file's, starts with the initials or name of the person it is for (`<user>`), so that the operator can tell whose files are on the machine.
`build` takes them from `user`, or else makes them from the Fusion account's name.
`generate` posts every program again once all toolpaths are valid, so the files on disk always match the toolpaths.

| Program | Contents |
|---|---|
| `<user>_<part>_top` | the top setup, except the tab cut with one setup |
| `<user>_<part>_bottom` | the bottom setup, if any, except the tab cut |
| `<user>_<part>_tabs` | the tab cut only, from the last setup; window machining only. Before running it, the operator hot-glues the part to the stock round it, so the freed part stays put |
