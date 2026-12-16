"""Create an ordered native Fusion NC program for one operator stage."""
import adsk.cam
import adsk.core
import adsk.fusion


def build_site(generator, prefix, args):
    """Build one named body in an existing master, preserving the other sites.

    Pass a freshly loaded carvera_cam module dictionary for each call.
    """
    g = generator['build'].__globals__
    if not prefix.strip() or g['SETUP_TAG'] != '(carvera-cam)' or not args.get('body'):
        raise ValueError('Use a fresh generator, an explicit site label and a named body')
    g.update(SETUP_TAG='(' + prefix + ')', LAYOUT_SKETCH=prefix,
             VISE_PREFIX=prefix + ' vise ', PART_COMPONENT=prefix + ' part',
             FACES_COMPONENT=prefix + ' faces', TABS_COMPONENT=prefix + ' tabs',
             HIDDEN_ATTR=(prefix, 'hidden'))
    # A master starts from new, explicit site geometry. Never run the legacy
    # document-wide cleanup or silently replace operations used by a stage.
    def check_new(cam, design):
        if cam and any(s.name.endswith(g['SETUP_TAG']) for s in cam.setups):
            raise ValueError('A setup already exists for ' + prefix)
    g['_delete_previous'] = check_new
    design = g['_design']()
    check_new(g['_cam'](create=False), design)
    body = g['_find_body'](args)
    if body.assemblyContext is None:
        # Store the part and its selected faces in the same assembly context.
        # Root-body selections in shared-plate CAM can disappear on reopening.
        if design.designIntent == adsk.fusion.DesignIntentTypes.PartDesignIntentType:
            design.designIntent = adsk.fusion.DesignIntentTypes.HybridDesignIntentType
        occ = design.rootComponent.occurrences.addNewComponent(adsk.core.Matrix3D.create())
        occ.component.name = prefix + ' workpiece'
        occ.component.features.copyPasteBodies.add(body)
        placed = occ.bRepBodies.item(0)
        args = dict(args, body=occ.fullPathName.replace('+', '/') + '/' + placed.name)
    generator['build'](dict(args, create_nc_programs=False))
    for setup in g['_cam']().setups:
        if not setup.name.startswith('Bottom') or not setup.name.endswith(g['SETUP_TAG']):
            continue
        faces = [o for o in setup.allOperations if o.name.startswith('Face')]
        rough = next((o for o in faces if 'finish' not in o.name), None)
        for finish in (o for o in faces if 'finish' in o.name):
            if rough is None:
                raise ValueError('Define a bounded finishing footprint for ' + setup.name)
            bound_finish_face(finish, rough)


def plate_post(source, clearance_mm):
    """Adapt the pinned three-axis Carvera post for a shared G54 plate stage."""
    import hashlib
    import math
    if hashlib.sha256(source.read_bytes()).hexdigest() != (
            'd6906aa250ccc3c81794a14d5c315aca13f2daeef91b33631b40f95eb8d2b38e'):
        raise ValueError('Review the updated Carvera post before applying the plate changes')
    if not math.isfinite(clearance_mm) or clearance_mm <= 0:
        raise ValueError('Positive verified plate clearance required')
    content = source.read_text(encoding='utf-8')
    changes = {
        'description = "Makera Carvera Community Post v1.4.6";':
            'description = "Carvera v1.4.6 - registered plate stages";',
        'function onSection() {': 'var resumeTool = false;\nfunction onSection() {',
        'var insertToolCall = isFirstSection() ||': 'var insertToolCall = resumeTool || isFirstSection() ||',
        '  var splitHere =': '  resumeTool = false;\n  var splitHere =',
        '    writeBlock(\n      sOutput.format(spindleSpeed),':
            '    sOutput.reset();\n    writeBlock(\n      sOutput.format(spindleSpeed),',
        '  case COMMAND_STOP:\n    writeComment("Stop");':
            '  case COMMAND_STOP:\n    resumeTool = true;\n    writeBlock(mFormat.format(5));'
            '\n    writeBlock(mFormat.format(400));\n    setCoolant(COOLANT_OFF);'
            '\n    if (getProperty("defaultUseExternalControl")) {writeBlock(mFormat.format(852));}'
            '\n    writeComment("Operator stop");',
        '  if (!retracted) {\n    if (getCurrentPosition().z < initialPosition.z) {\n'
        '      writeBlock(gMotionModal.format(0), zOutput.format(initialPosition.z));\n    }\n  }':
            '  var plateClearance = toPreciseUnit(%s, MM);\n' % float(clearance_mm)
            + '  writeBlock(gAbsIncModal.format(90), gMotionModal.format(0),'
            ' zOutput.format(Math.max(plateClearance, initialPosition.z)));',
        '  writeJetCodes(true);\n}':
            '  writeBlock(gMotionModal.format(0), zOutput.format(initialPosition.z));\n'
            '  writeJetCodes(true);\n}',
    }
    for old, new in changes.items():
        if content.count(old) != 1:
            raise ValueError('Unexpected Carvera post structure at ' + old)
        content = content.replace(old, new)
    return adsk.cam.PostConfiguration.createFromContent(content)


def assign_slot(operation, number):
    if number not in range(1, 7):
        raise ValueError('Invalid Carvera ATC slot: %s' % number)
    if int(operation.tool.parameters.itemByName('tool_number').value.value) == number:
        return
    preset = operation.toolPreset
    preset_name = preset.name
    tool = adsk.cam.Tool.createFromJson(operation.tool.toJson())
    tool.parameters.itemByName('tool_number').expression = str(number)
    operation.tool = tool
    if operation.toolPreset.name != preset_name:
        operation.toolPreset = preset
    if operation.toolPreset.name != preset_name:
        raise RuntimeError('Fusion changed the cutting preset for ' + operation.name)
    if int(operation.tool.parameters.itemByName('tool_number').value.value) != number:
        raise RuntimeError('Fusion did not retain the assigned tool slot')


def bound_finish_face(finish, rough):
    """Constrain finish facing to the site's verified rough-facing footprint."""
    r = rough.parameters.itemByName('pockets').value.getCurveSelections().item(0)
    if r.objectType != adsk.cam.FaceContourSelection.classType():
        raise ValueError('Expected explicit closed geometry on the rough-facing operation')
    p = finish.parameters
    p.itemByName('useStockContours').expression = rough.parameters.itemByName('useStockContours').expression
    contours = p.itemByName('pockets').value
    selections = contours.getCurveSelections()
    selections.clear()
    sel = selections.createNewFaceContourSelection()
    sel.inputGeometry = list(r.inputGeometry)
    sel.loopType = r.loopType
    sel.sideType = r.sideType
    contours.applyCurveSelections(selections)


def program(cam, name, operations, post, folder):
    if not operations or len({op.operationId for op in operations}) != len(operations):
        raise ValueError('An NC stage requires a nonempty list of unique operations')
    if any(n.name == name for n in cam.ncPrograms):
        raise ValueError('NC program already exists: ' + name)
    inp = cam.ncPrograms.createInput()
    inp.displayName = name
    inp.operations = operations
    for key, value in [('nc_program_name', name), ('nc_program_filename', name),
                       ('nc_program_output_folder', str(folder).replace(chr(92), '/'))]:
        inp.parameters.itemByName(key).value.value = value
    inp.parameters.itemByName('nc_program_openInEditor').expression = 'false'
    nc = cam.ncPrograms.add(inp)
    nc.postConfiguration = post
    return nc
