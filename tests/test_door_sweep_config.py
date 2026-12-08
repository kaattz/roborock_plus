"""Geometry drafts stay editable; invalid physical values never become a model."""

import pytest

import garage_pkg_loader  # noqa: F401
from _garage_pkg import garage_config


@pytest.fixture
def validate():
    function = getattr(garage_config, 'validate_door_parameters', None)
    assert callable(function), 'Door parameters are not validated yet'
    return function


def complete(**changes):
    value = dict(door_type='lift_up', door_heading_deg=0, dock_to_door_mm=1000,
                 door_lateral_offset_mm=0, door_width_mm=800,
                 door_panel_height_mm=600, door_sweep_side='outside',
                 robot_diameter_mm=350, safety_margin_mm=100)
    value.update(changes)
    return value


def test_old_binding_and_incomplete_draft_are_not_fabricated(validate):
    assert validate({}) == {}
    assert validate({'door_type': 'unconfigured'}) == {'door_type': 'unconfigured'}
    assert validate({'door_type': 'swing_single'}) == {'door_type': 'swing_single'}
    assert garage_config.validate_binding({'enabled': False, 'door_type': 'swing_single'})['door_type'] == 'swing_single'
    assert garage_config.validate_binding({}) == {'enabled': False}


@pytest.mark.parametrize('value', [{}, {'door_type': 'unconfigured'}, {'door_type': 'lift_up'}])
def test_incomplete_is_not_runtime_geometry(validate, value):
    with pytest.raises(garage_config.GarageConfigError) as err:
        validate(value, complete=True)
    assert err.value.reason == 'geometry_unconfirmed'


@pytest.mark.parametrize('key', [
    'door_heading_deg', 'dock_to_door_mm', 'door_lateral_offset_mm', 'door_width_mm',
    'door_panel_height_mm', 'door_leaf_width_mm', 'door_left_leaf_width_mm',
    'door_right_leaf_width_mm', 'robot_diameter_mm', 'safety_margin_mm',
])
@pytest.mark.parametrize('bad', [True, False, None, float('nan'), float('inf'), '100'])
def test_nonfinite_and_coerced_numbers_rejected_even_in_draft(validate, key, bad):
    with pytest.raises(garage_config.GarageConfigError) as err:
        validate({key: bad})
    assert err.value.field == key


@pytest.mark.parametrize('key', ['dock_to_door_mm', 'door_width_mm', 'door_panel_height_mm',
                                'robot_diameter_mm', 'safety_margin_mm'])
@pytest.mark.parametrize('bad', [0, -1])
def test_lengths_and_margin_positive(validate, key, bad):
    with pytest.raises(garage_config.GarageConfigError):
        validate({key: bad})


@pytest.mark.parametrize('bad', [-1, 360, 720])
def test_heading_range(validate, bad):
    with pytest.raises(garage_config.GarageConfigError):
        validate({'door_heading_deg': bad})


@pytest.mark.parametrize('key,bad', [('door_type', 'sliding'), ('door_type', 'unknown'),
                                   ('door_hinge_side', 'top'), ('door_sweep_side', 'auto')])
def test_unsupported_enums_rejected(validate, key, bad):
    with pytest.raises(garage_config.GarageConfigError):
        validate({key: bad})


def test_complete_model_copies_only_geometry_fields(validate):
    value = complete(cover_entity_id='cover.unrelated')
    result = validate(value, complete=True)
    assert 'cover_entity_id' not in result
    assert result == complete()
    assert result is not value


@pytest.mark.parametrize('missing', ['door_heading_deg', 'door_lateral_offset_mm',
                                   'door_panel_height_mm', 'safety_margin_mm'])
def test_required_fields_not_defaulted(validate, missing):
    value = complete()
    del value[missing]
    with pytest.raises(garage_config.GarageConfigError) as err:
        validate(value, complete=True)
    assert err.value.reason == 'geometry_unconfirmed'
    assert err.value.field == missing


def test_double_requires_both_measured_leaf_widths(validate):
    value = complete(door_type='swing_double', door_left_leaf_width_mm=300)
    with pytest.raises(garage_config.GarageConfigError) as err:
        validate(value, complete=True)
    assert err.value.field == 'door_right_leaf_width_mm'
    value['door_right_leaf_width_mm'] = 500
    assert validate(value, complete=True)['door_left_leaf_width_mm'] == 300


def test_binding_validation_rejects_invalid_supplied_geometry():
    with pytest.raises(garage_config.GarageConfigError):
        garage_config.validate_binding({'enabled': False, 'robot_diameter_mm': float('nan')})


def test_unrepresentable_integer_rejected_as_configuration_error(validate):
    with pytest.raises(garage_config.GarageConfigError):
        validate({'robot_diameter_mm': 10 ** 500})
