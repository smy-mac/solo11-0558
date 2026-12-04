from fractions import Fraction


def alignment(stop_mm):
    return dict(stop_mm=stop_mm, aligned=abs(stop_mm) <= 50,
                status='ALIGNED' if abs(stop_mm) <= 50 else 'MISALIGNED')


def load(pressure_pa):
    pressure = Fraction(pressure_pa)
    force = abs(pressure) / 2
    return dict(pressure_pa=pressure, deformation_mm=abs(pressure) / 10,
                force_n=force, overload=force > 40)


def sample(mode, current, previous=0):
    if mode in ('joint', 'wave'):
        pulse = current['pulse_pa']
        old = Fraction(previous)
        return dict(**load(old / 2 + pulse), previous_pa=old, pulse_pa=pulse,
                    evidence_type='PULSE_SAMPLE')
    return dict(**load(current['pressure_pa']), previous_pa=None, pulse_pa=None,
                evidence_type='EXTERNAL_PRESSURE')
