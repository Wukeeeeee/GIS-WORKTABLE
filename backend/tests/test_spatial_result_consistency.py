import copy
import geopandas as gpd
import pytest
from shapely.geometry import box
from backend.services import tools as T, spatial_robust
from backend.services.tool_modules import runtime, vector

pytestmark = pytest.mark.usefixtures('isolated_tool_runtime')

def seed():
    for name, geoms in [('a', [box(0, 0, .01, .01), box(.02, 0, .03, .01)]),
                        ('b', [box(-.01, -.01, .04, .02)])]:
        runtime._register_layer(name, gpd.GeoDataFrame(geometry=geoms, crs=4326).__geo_interface__)

def count(name):
    return len(runtime._registered_layers[name]['geojson']['features'])

@pytest.mark.parametrize('kind', ['buffer', 'rings', 'intersect'])
def test_mid_failure_and_retry(monkeypatch, kind):
    seed()
    monkeypatch.setattr(spatial_robust, 'estimate_tier', lambda g: {'tier': 'chunked', 'segments': 2})
    tool, args, output, expected = {
        'buffer': (T.spatial_buffer, {'layer_name': 'a', 'distance': 100}, 'a_缓冲区', 2),
        'rings': (T.spatial_multi_ring_buffer, {'layer_name': 'a', 'distances': '100,200'}, 'a_多环m', 4),
        'intersect': (T.spatial_intersect, {'layer_a': 'a', 'layer_b': 'b'}, 'a_∩_b', 2),
    }[kind]
    baseline = tool.invoke(args)
    assert '失败' not in baseline
    assert count(output) == expected
    before = copy.deepcopy(runtime._registered_layers)
    runtime._pending_layers.clear()
    original = gpd.overlay if kind == 'intersect' else gpd.GeoSeries.buffer
    calls = []
    def fail_second(*a, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError('injected second operation failure')
        return original(*a, **kw)
    with monkeypatch.context() as m:
        m.setattr(gpd if kind == 'intersect' else gpd.GeoSeries,
                  'overlay' if kind == 'intersect' else 'buffer', fail_second)
        result = tool.invoke(args)
    assert len(calls) == 2
    if kind == 'intersect':
        assert '1 批失败已跳过' in result
        assert count(output + '_1') == 1
        assert runtime._registered_layers[output] == before[output]
        assert len(runtime._pending_layers) == 1
    else:
        assert '失败:' in result
        assert runtime._registered_layers == before
        assert runtime._pending_layers == []
    retry = tool.invoke(args)
    assert '失败' not in retry
    retry_name = output + ('_2' if kind == 'intersect' else '_1')
    assert count(retry_name) == expected


def test_intersect_statistics_failure_does_not_publish(monkeypatch):
    seed()
    before = copy.deepcopy(runtime._registered_layers)
    def fail(*a, **kw):
        raise RuntimeError('injected statistics failure after overlay')
    with monkeypatch.context() as m:
        m.setattr(vector, '_gdf_area_km2', fail)
        result = T.spatial_intersect.invoke({'layer_a': 'a', 'layer_b': 'b'})
    assert result.startswith('相交分析失败:')
    assert runtime._registered_layers == before
    assert runtime._pending_layers == []
    assert '相交分析完成' in T.spatial_intersect.invoke({'layer_a': 'a', 'layer_b': 'b'})
    assert count('a_∩_b') == 2


def test_intersect_partial_has_machine_readable_warning(monkeypatch):
    import json
    from backend.services.graph import _stream_tool_warning
    seed()
    monkeypatch.setattr(spatial_robust, 'estimate_tier', lambda g: {'tier': 'chunked', 'segments': 2})
    original = gpd.overlay
    calls = []
    def fail_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError('second batch')
        return original(*args, **kwargs)
    monkeypatch.setattr(gpd, 'overlay', fail_second)
    output = T.spatial_intersect.invoke({'layer_a': 'a', 'layer_b': 'b'})
    assert _stream_tool_warning(output)
    value = json.loads(output)
    assert value['status'] == 'partial'
    assert value['feature_count'] == count(value['layer_name']) == 1


def test_repeated_intersect_preserves_existing_result():
    seed()
    args = {'layer_a': 'a', 'layer_b': 'b'}
    T.spatial_intersect.invoke(args)
    previous = copy.deepcopy(runtime._registered_layers['a_∩_b'])
    output = T.spatial_intersect.invoke(args)
    assert runtime._registered_layers['a_∩_b'] == previous
    assert count('a_∩_b_1') == 2
    assert 'a_∩_b_1' in output


def test_spatial_partial_survives_actual_stream(monkeypatch):
    import json
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage, ToolMessage, HumanMessage, SystemMessage
    from backend.services import graph
    from backend.services.llm_config import LLMConfig
    seed()
    monkeypatch.setattr(spatial_robust, 'estimate_tier', lambda g: {'tier': 'chunked', 'segments': 2})
    original = gpd.overlay
    calls = []
    def fail_second(*a, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError('second batch')
        return original(*a, **kw)
    monkeypatch.setattr(gpd, 'overlay', fail_second)
    class FakeAgent:
        def stream(self, payload, config=None, **kwargs):
            base = list(payload['messages'])
            args = {'layer_a': 'a', 'layer_b': 'b'}
            ai = AIMessage(content='', tool_calls=[{'name': 'spatial_intersect', 'args': args, 'id': 'spatial-1', 'type': 'tool_call'}])
            yield {'messages': base + [ai]}
            result = T.spatial_intersect.invoke(args)
            msg = ToolMessage(content=result, name='spatial_intersect', tool_call_id='spatial-1')
            yield {'messages': base + [ai, msg]}
            yield {'messages': base + [ai, msg, AIMessage(content='部分完成')]}
    from backend.services import privacy_service
    monkeypatch.setattr(privacy_service, 'session_protected', lambda sid: False)
    monkeypatch.setattr(graph, '_should_use_agent', lambda *a: True)
    monkeypatch.setattr(graph.task_manager, 'find_or_create_task', lambda *a, **kw: 'spatial-test-task')
    monkeypatch.setattr(graph, 'build_llm', lambda cfg: SimpleNamespace())
    monkeypatch.setattr(graph, 'create_react_agent', lambda *a, **kw: FakeAgent())
    lines = list(graph.run_agent_stream([SystemMessage(content='test'), HumanMessage(content='相交')],
        cfg=LLMConfig(api_key='mock', base_url='http://mock', model='mock'),
        original_message='相交', session_id='spatial-consistency-stream'))
    events = [json.loads(line[6:]) for line in lines if line.startswith('data: ')]
    assert any(e.get('type') == 'tool_end' for e in events), events
    event = next(e for e in events if e.get('type') == 'tool_end')
    assert event['has_warning'] is True
    assert event['is_error'] is False
    assert event['status'] == 'partial'

@pytest.mark.parametrize('kind', ['difference', 'clip'])
@pytest.mark.parametrize('fault', ['second_batch', 'statistics'])
def test_related_overlay_failure_contract(monkeypatch, kind, fault):
    import json
    from backend.services.graph import _stream_tool_warning
    seed()
    runtime._register_layer('b', gpd.GeoDataFrame(geometry=[box(.005, -.01, .025, .02)], crs=4326).__geo_interface__)
    monkeypatch.setattr(spatial_robust, 'estimate_tier', lambda g: {'tier': 'chunked', 'segments': 2})
    tool, args, name = ((T.spatial_difference, {'layer_a': 'a', 'layer_b': 'b'}, 'a_减_b')
                        if kind == 'difference' else (T.spatial_clip, {'layer_name': 'a', 'clip_layer': 'b'}, 'a_裁剪'))
    assert '失败' not in tool.invoke(args)
    assert count(name) == 2
    before = copy.deepcopy(runtime._registered_layers)
    runtime._pending_layers.clear()
    original = gpd.overlay if kind == 'difference' else gpd.clip
    calls = []
    def fail_second(*a, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError('second batch')
        return original(*a, **kw)
    def fail_stats(*a, **kw):
        raise RuntimeError('statistics after completed overlay')
    with monkeypatch.context() as m:
        if fault == 'second_batch':
            m.setattr(gpd, 'overlay' if kind == 'difference' else 'clip', fail_second)
        else:
            m.setattr(vector, '_gdf_area_km2', fail_stats)
        result = tool.invoke(args)
    assert runtime._registered_layers[name] == before[name]
    if fault == 'second_batch':
        assert len(calls) == 2
        assert _stream_tool_warning(result)
        value = json.loads(result)
        assert count(value['layer_name']) == value['feature_count'] == 1
        assert len(runtime._pending_layers) == 1
    else:
        assert '失败:' in result
        assert runtime._registered_layers == before
        assert runtime._pending_layers == []
    retry = tool.invoke(args)
    retry_name = name + ('_2' if fault == 'second_batch' else '_1')
    assert retry_name in retry
    assert count(retry_name) == 2
    assert runtime._registered_layers[name] == before[name]


@pytest.mark.parametrize('kind', [
    'union', 'centroid', 'dissolve', 'voronoi', 'select_attr', 'directional',
])
def test_repeated_vector_tools_preserve_existing_result(kind):
    import json
    from shapely.geometry import Point
    pts = gpd.GeoDataFrame(
        {'grp': ['A', 'A', 'A', 'B', 'B', 'B'], 'val': [1, 2, 3, 4, 5, 6]},
        geometry=[Point(0, 0), Point(0.01, 0), Point(0, 0.01),
                  Point(0.02, 0), Point(0.03, 0), Point(0.02, 0.01)],
        crs=4326,
    )
    polys_a = gpd.GeoDataFrame(
        {'grp': ['A', 'A'], 'val': [10, 20]},
        geometry=[box(0, 0, 0.01, 0.01), box(0.01, 0, 0.02, 0.01)],
        crs=4326,
    )
    polys_b = gpd.GeoDataFrame(
        {'tag': ['X']},
        geometry=[box(0.005, 0, 0.015, 0.01)],
        crs=4326,
    )
    runtime._register_layer('pts', pts.__geo_interface__)
    runtime._register_layer('polys_a', polys_a.__geo_interface__)
    runtime._register_layer('polys_b', polys_b.__geo_interface__)

    tool, args, base_name = {
        'union': (T.spatial_union, {'layer_a': 'polys_a', 'layer_b': 'polys_b'}, 'polys_a__polys_b'),
        'centroid': (T.spatial_centroid, {'layer_name': 'polys_a'}, 'polys_a_质心'),
        'dissolve': (T.spatial_dissolve, {'layer_name': 'polys_a', 'group_by': 'grp'}, 'polys_a_按grp融合'),
        'voronoi': (T.spatial_voronoi, {'layer_name': 'pts'}, 'pts_泰森'),
        'select_attr': (T.spatial_select_by_attribute, {'layer_name': 'polys_a', 'field': 'val', 'operator': '>', 'value': '5'}, 'polys_a_按val>5'),
        'directional': (T.directional_distribution, {'layer_name': 'pts', 'group_field': 'grp'}, 'pts_标准差椭圆'),
    }[kind]

    first = tool.invoke(args)
    assert '失败' not in first and '错误' not in first, first
    assert base_name in runtime._registered_layers
    previous = copy.deepcopy(runtime._registered_layers[base_name])

    second = tool.invoke(args)
    assert '失败' not in second and '错误' not in second, second
    assert runtime._registered_layers[base_name] == previous
    second_name = f'{base_name}_1'
    assert second_name in runtime._registered_layers
    assert second_name in second
    if kind == 'directional':
        _, _, summary_raw = second.rpartition('\nSTATS_SUMMARY: ')
        assert json.loads(summary_raw)['layer_out'] == second_name


def test_repeated_contours_and_least_cost_preserve_existing_result(tmp_path):
    import numpy as np
    import rasterio
    from rasterio.transform import from_origin
    from shapely.geometry import Point

    dem_path = tmp_path / 'dem.tif'
    dem = np.array([[10.0, 20.0, 30.0], [15.0, 25.0, 35.0], [20.0, 30.0, 40.0]], dtype=np.float32)
    with rasterio.open(
        dem_path, 'w', driver='GTiff', height=3, width=3, count=1,
        dtype='float32', crs='EPSG:4326', transform=from_origin(112.0, 28.03, 0.01, 0.01),
    ) as dst:
        dst.write(dem, 1)
    runtime._register_raster_layer('dem_r', {'bounds': [112.0, 28.0, 112.03, 28.03]}, source_path=str(dem_path))

    c1 = T.extract_contours.invoke({'layer_name': 'dem_r', 'interval': 5.0})
    assert '失败' not in c1, c1
    prev_c = copy.deepcopy(runtime._registered_layers['dem_r_contour'])
    c2 = T.extract_contours.invoke({'layer_name': 'dem_r', 'interval': 5.0})
    assert runtime._registered_layers['dem_r_contour'] == prev_c
    assert 'dem_r_contour_1' in runtime._registered_layers
    assert 'dem_r_contour_1' in c2

    cost_path = tmp_path / 'cost.tif'
    cost = np.ones((3, 3), dtype=np.float32)
    with rasterio.open(
        cost_path, 'w', driver='GTiff', height=3, width=3, count=1,
        dtype='float32', crs='EPSG:4326', transform=from_origin(112.0, 28.03, 0.01, 0.01),
    ) as dst:
        dst.write(cost, 1)
    runtime._register_raster_layer('cost_r', {'bounds': [112.0, 28.0, 112.03, 28.03]}, source_path=str(cost_path))
    runtime._register_layer('src_pt', gpd.GeoDataFrame(geometry=[Point(112.005, 28.025)], crs=4326).__geo_interface__)
    runtime._register_layer('dst_pt', gpd.GeoDataFrame(geometry=[Point(112.025, 28.005)], crs=4326).__geo_interface__)

    l1 = T.least_cost_path.invoke({'cost_layer': 'cost_r', 'source_layer': 'src_pt', 'destination_layer': 'dst_pt'})
    assert '失败' not in l1 and '错误' not in l1, l1
    prev_l = copy.deepcopy(runtime._registered_layers['src_pt_到_dst_pt_代价路径'])
    l2 = T.least_cost_path.invoke({'cost_layer': 'cost_r', 'source_layer': 'src_pt', 'destination_layer': 'dst_pt'})
    assert runtime._registered_layers['src_pt_到_dst_pt_代价路径'] == prev_l
    assert 'src_pt_到_dst_pt_代价路径_1' in runtime._registered_layers
    assert 'src_pt_到_dst_pt_代价路径_1' in l2


def test_dissolve_repairs_bowtie_and_rejects_empty_geometries():
    from shapely.geometry import Polygon

    bowtie = Polygon([(0, 0), (0.02, 0.02), (0.02, 0), (0, 0.02), (0, 0)])
    assert not bowtie.is_valid
    runtime._register_layer('bowtie', gpd.GeoDataFrame({'grp': ['A']}, geometry=[bowtie], crs=4326).__geo_interface__)
    res = T.spatial_dissolve.invoke({'layer_name': 'bowtie', 'group_by': 'grp'})
    assert '融合完成' in res, res
    assert 'bowtie_按grp融合' in runtime._registered_layers

    runtime._register_layer('empty_geom', {'type': 'FeatureCollection', 'features': [
        {'type': 'Feature', 'properties': {'grp': 'A'}, 'geometry': None},
    ]})
    before = copy.deepcopy(runtime._registered_layers)
    empty_res = T.spatial_dissolve.invoke({'layer_name': 'empty_geom'})
    assert empty_res.startswith('融合失败:'), empty_res
    assert runtime._registered_layers == before
