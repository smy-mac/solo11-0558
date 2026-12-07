from . import drive, egress, wave


def seed(request):
    groups = {}
    for name, sample in sorted(request['groups'].items()):
        groups[name] = dict(
            leaves={side: dict(mm=sample[f'{side}_mm'], rated_mm_s=sample[f'{side}_speed'])
                    for side in ('left', 'right')},
            mechanical=drive.initial(sample),
            wave=dict(**wave.load(0), previous_pa=None, pulse_pa=None, evidence_type='SEED'),
            gap=dict(occupied=None, occupied_count=0, clear_count=0, latched=False, status='CLEAR'),
            load=None, motion=None, witness=None, passage=None, sample=None,
        )
    people = request['people']
    queue = dict(initial=people, waiting_before=people, remaining=people, departed=0,
                 passed=0, width_mm=None, capacity=None, estimated_seconds=0 if not people else None,
                 actual_seconds=0 if not people else None)
    state = dict(parking=None, groups=groups, queue=queue)
    if 'roster' in request:
        state['roster'] = [dict(name=item['name'], groups=sorted(item['groups']))
                           for item in request['roster']]
    return state


def advance(old, mode, request):
    parking = wave.alignment(request['stop_mm'])
    parking['evidence_type'] = 'STOP_SAMPLE' if mode in ('joint', 'wave') else 'EXTERNAL_STOP'
    groups = {}
    for name, before in old['groups'].items():
        sample = request['groups'][name]
        pressure = wave.sample(mode, sample, before['wave']['pressure_pa'])
        latest_wave = pressure if mode in ('joint', 'wave') else before['wave']
        leaves = before['leaves']
        mechanical = before['mechanical']
        gap = before['gap']
        motion = witness = passage = None
        if mode in ('joint', 'drive'):
            mechanical, motion = drive.move(mechanical, leaves, sample, pressure, parking)
            leaves = {side: dict(item, mm=motion['actual_mm'][side]) for side, item in leaves.items()}
        if mode in ('joint', 'egress'):
            gap = egress.gap_update(gap, sample['gap'])
        if mode in ('joint', 'drive'):
            gap_clear = gap['status'] == 'CLEAR' if mode == 'joint' else sample['gap_clear']
            mechanical, witness = drive.finish(mechanical, motion, pressure, gap_clear,
                                                request['tick'], before.get('witness'))
            motion.update(lock_before=before['mechanical']['lock'], lock_after=mechanical['lock'],
                          phase_before=before['mechanical']['phase'], phase_after=mechanical['phase'],
                          powered_before=before['mechanical']['powered'], powered_after=mechanical['powered'],
                          isolation_before=before['mechanical']['isolation'],
                          isolation_after=mechanical['isolation'])
        if mode == 'egress':
            leaves = {side: dict(item, mm=sample[f'{side}_mm']) for side, item in leaves.items()}
            mechanical = dict(mechanical, lock='FREE', isolation=['EXTERNAL_ISOLATION'] if sample['isolated'] else [])
        if mode in ('joint', 'egress'):
            positions = {side: item['mm'] for side, item in leaves.items()}
            passage = egress.passage(positions, pressure, parking, mechanical, gap, sample.get('beam', False))
        groups[name] = dict(leaves=leaves, mechanical=mechanical, gap=gap, wave=latest_wave,
                            load=pressure, motion=motion, witness=witness, passage=passage,
                            sample=dict(type={'joint': 'JOINT_SAMPLE', 'wave': 'WAVE_SAMPLE',
                                              'drive': 'EXTERNAL_DRIVE', 'egress': 'EXTERNAL_EGRESS'}[mode],
                                        values=sample))
    queue = old['queue']
    if mode in ('joint', 'egress'):
        queue = egress.allocate(queue, {name: row['passage'] for name, row in groups.items()}, request['tick'])
    return dict(parking=parking, groups=groups, queue=queue)
