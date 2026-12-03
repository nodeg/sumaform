import contextlib
import gzip
import io
import json
import os
import tempfile
import unittest

import deploy_report as dr

# One apply: a volume and two domains start at 0. The domain A ends at 44 s, the domain C at 100 s. The
# provisionings P and Q depend on A but only start at 100 s, when C frees a slot. P takes 5 minutes, Q 1 minute.
A = 'module.m.module.h.libvirt_domain.domain[0]'
B = 'module.m.module.h.libvirt_volume.main_disk[0]'
C = 'module.k.module.h.libvirt_domain.domain[0]'
P = 'module.m.module.h.terraform_data.provisioning[0]'
Q = 'module.n.module.h.terraform_data.provisioning[0]'


def stamp(seconds):
    return '[2026-12-02T10:%02d:%02dZ] ' % (seconds // 60, seconds % 60)


LINES = [
    (0, 'Plan: 5 to add, 0 to change, 0 to destroy.'),
    (0, A + ': Creating...'), (0, B + ': Creating...'), (0, C + ': Creating...'),
    (5, B + ': Creation complete after 5s [id=1]'),
    (44, A + ': Creation complete after 44s [id=2]'),
    (100, C + ': Creation complete after 1m40s [id=3]'),
    (100, P + ': Creating...'), (100, Q + ': Creating...'),
    (160, Q + ': Creation complete after 1m0s [id=4]'),
    (400, P + ': Creation complete after 5m0s [id=5]'),
    (400, 'Apply complete! Resources: 5 added, 0 changed, 0 destroyed.'),
]

# What `tofu graph` prints: P depends on A, Q on A through an output and a resource that was not applied
GRAPH = '''digraph {
  compound = "true"
  newrank = "true"
  subgraph "root" {
    "[root] module.m.module.h.libvirt_domain.domain (expand)" -> "[root] module.m.module.h.libvirt_volume.main_disk (expand)"
    "[root] module.m.module.h.terraform_data.provisioning (expand)" -> "[root] module.m.module.h.libvirt_domain.domain (expand)"
    "[root] module.n.module.h.terraform_data.provisioning (expand)" -> "[root] module.n.module.h.var.grains (expand)"
    "[root] module.n.module.h.var.grains (expand)" -> "[root] module.n.module.h.libvirt_combustion.combustion_disk (expand)"
    "[root] module.n.module.h.libvirt_combustion.combustion_disk (expand)" -> "[root] module.m.output.configuration (expand)"
    "[root] module.m.output.configuration (expand)" -> "[root] module.m.local.configuration (expand)"
    "[root] module.m.local.configuration (expand)" -> "[root] module.m.module.h.libvirt_domain.domain (expand)"
    "[root] module.m.module (close)" -> "[root] module.m.module.h.terraform_data.provisioning (expand)"
  }
}
'''


def write(folder, name, text):
    path = os.path.join(folder, name)
    with open(path, 'w') as f:
        f.write(text)
    return path


def load(path):
    apply = dr.Apply()
    events = dr.read_log(path, apply)
    dr.build_operations(apply, events)
    return apply


class TestParsing(unittest.TestCase):
    def test_timestamps(self):
        base = dr.parse_timestamp('2026-12-02T10:00:00Z')
        self.assertEqual(dr.parse_timestamp('[2026-12-02T10:00:00.250Z] text'), base + 0.25)
        self.assertEqual(dr.parse_timestamp('2026-12-02T11:00:00+0100'), base)
        self.assertEqual(dr.parse_timestamp('2026-12-02T11:00:00+01:00'), base)
        self.assertEqual(dr.parse_timestamp('2026-12-02 10:00:01'), base + 1)
        self.assertIsNone(dr.parse_timestamp('no timestamp'))

    def test_updates_and_deletions_are_started_with_the_id_of_the_resource(self):
        # What terraform prints: "Creating..." has no id, "Modifying..." and "Destroying..." have one
        lines = [(0, A + ': Modifying... [id=abc]'), (3, A + ': Modifications complete after 3s [id=abc]'),
                 (3, B + ': Destroying... [id=def]'), (5, B + ': Destruction complete after 2s')]
        with tempfile.TemporaryDirectory() as folder:
            apply = load(write(folder, 'apply.log', '\n'.join(stamp(t) + x for t, x in lines) + '\n'))
        self.assertTrue(apply.has_times)
        self.assertEqual([(o.resource, o.start is not None, o.end - o.start) for o in apply.operations],
                         [(A, True, 3), (B, True, 2)])

    def test_a_key_with_spaces_is_part_of_the_address(self):
        volume = 'module.k.libvirt_volume.volumes["opensuse 15 sp5"]'
        lines = [(0, volume + ': Creating...'),
                 # the output of a provisioner is not the start of a resource, even when it looks like one
                 (1, P + ' (remote-exec): Creating...'), (1, P + ' (remote-exec): salt: Creating...'),
                 (5, volume + ': Creation complete after 5s [id=1]')]
        with tempfile.TemporaryDirectory() as folder:
            apply = load(write(folder, 'apply.log', '\n'.join(stamp(t) + x for t, x in lines) + '\n'))
        self.assertEqual([(o.resource, o.end - o.start) for o in apply.operations], [(volume, 5)])

    def test_durations(self):
        self.assertEqual(dr.parse_duration('5m37s'), 337)
        self.assertEqual(dr.parse_duration('1h2m3s'), 3723)
        self.assertEqual(dr.format_duration(337), '5m37s')
        self.assertEqual(dr.format_duration(44), '44s')

    def test_short_name(self):
        self.assertEqual(dr.short_name('module.cucumber_testsuite.module.server_containerized[0].module.'
                                       'server_containerized.module.host.terraform_data.provisioning[0]'),
                         'cucumber_testsuite.server_containerized[0].terraform_data.provisioning[0]')
        self.assertEqual(dr.short_name(P), 'm.h.terraform_data.provisioning[0]')

    def test_operations_from_a_log(self):
        with tempfile.TemporaryDirectory() as folder:
            apply = load(write(folder, 'apply.log', '\n'.join(stamp(t) + x for t, x in LINES) + '\n'))
        self.assertTrue(apply.has_times)
        self.assertEqual(len(apply.operations), 5)
        p = [o for o in apply.operations if o.resource == P][0]
        self.assertEqual(p.end - p.start, 300)
        self.assertEqual(p.seconds, 300)
        self.assertEqual(apply.done_time - apply.plan_time, 400)

    def test_colors_and_other_timestamp_formats(self):
        with tempfile.TemporaryDirectory() as folder:
            text = '[2026-12-02T11:00:00+0100] \x1b[1m' + A + ': Creating...\x1b[0m\n' \
                   '[2026-12-02T11:00:44+0100] ' + A + ': Creation complete after 44s\n'
            apply = load(write(folder, 'apply.log', text))
        self.assertEqual([(o.resource, o.end - o.start) for o in apply.operations], [(A, 44)])

    def test_timings_file_of_terracumber(self):
        events = [{'ts': '2026-12-02T10:00:00.000+00:00', 'event': 'start', 'resource': A, 'action': 'Creating'},
                  {'ts': '2026-12-02T10:00:44.500+00:00', 'event': 'complete', 'resource': A, 'action': 'Creation',
                   'seconds': 44.0}]
        with tempfile.TemporaryDirectory() as folder:
            path = write(folder, 'timings.jsonl', '\n'.join(json.dumps(e) for e in events) + '\n')
            apply = dr.Apply()
            dr.build_operations(apply, dr.events_from_timings(path))
        self.assertEqual(apply.operations[0].end - apply.operations[0].start, 44.5)
        self.assertEqual(apply.operations[0].seconds, 44.0)


class TestGraph(unittest.TestCase):
    def setUp(self):
        with tempfile.TemporaryDirectory() as folder:
            self.graph = dr.read_graph(write(folder, 'graph.dot', GRAPH))

    def test_direct_dependencies_stop_at_resources(self):
        # variables, locals and outputs are crossed, resources are the dependencies
        self.assertEqual(self.graph['module.m.module.h.terraform_data.provisioning'],
                         {'module.m.module.h.libvirt_domain.domain'})
        self.assertEqual(self.graph['module.m.module.h.libvirt_domain.domain'],
                         {'module.m.module.h.libvirt_volume.main_disk'})

    def test_a_resource_that_was_not_applied_is_skipped_over(self):
        by_name = {'module.m.module.h.libvirt_domain.domain': ['domain operation']}
        name = 'module.n.module.h.terraform_data.provisioning'
        # Its direct dependency is the combustion disk, which has no operation: what it waits for counts
        self.assertEqual(self.graph[name], {'module.n.module.h.libvirt_combustion.combustion_disk'})
        self.assertEqual(dr.effective_dependencies(name, self.graph, by_name), {'module.m.module.h.libvirt_domain.domain'})


class TestReport(unittest.TestCase):
    def report(self, graph=True, lines=LINES, parallelism=3, names='short'):
        with tempfile.TemporaryDirectory() as folder:
            apply = load(write(folder, 'apply.log', '\n'.join(stamp(t) + x for t, x in lines) + '\n'))
            g = dr.read_graph(write(folder, 'graph.dot', GRAPH)) if graph else None
        return '\n'.join(dr.report(apply, g, parallelism, names=names))

    def test_summary_and_slowest(self):
        text = self.report()
        self.assertIn('Resources: 5 created', text)
        self.assertIn('First resource start to last resource end: 6m40s', text)
        self.assertIn('From the plan to "Apply complete": 6m40s', text)
        slowest = text.split('Slowest resources')[1].split('\n\n')[0].splitlines()
        self.assertIn('5m0s  created    m.h.terraform_data.provisioning[0]', slowest[1])
        self.assertIn('1m40s  created    k.h.libvirt_domain.domain[0]', slowest[2])
        self.assertNotIn('WARNING', text)

    def test_parallelism(self):
        # 3 operations in flight from 0 to 5 s, then 2 until 44, then 1 until 100, then 2 (P and Q) until 160
        text = self.report(parallelism=3)
        self.assertIn('at most 3 at the same time', text)
        self.assertIn('the limit of 3 was reached 1% of the time', text)
        # at least 2 in flight from 0 to 44 s and from 100 to 160 s: 104 of 400 s
        self.assertIn('the limit of 2 was reached 26% of the time', self.report(parallelism=2))

    def test_critical_path_with_the_graph_follows_the_dependencies(self):
        text = self.report(graph=True)
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertIn('from the graph', path)
        self.assertIn('m.h.libvirt_domain.domain[0]', path)
        self.assertNotIn('k.h.libvirt_domain', path)
        self.assertIn('(started 56s after the previous one ended)', path)

    def test_critical_path_without_the_graph_follows_what_ended_before(self):
        path = self.report(graph=False).split('Critical path')[1].split('\n\n')[0]
        self.assertIn('add --graph to tell', path)
        self.assertIn('k.h.libvirt_domain.domain[0]', path)  # it ended when P started: a dependency or a free slot

    def test_waiting_for_a_free_slot(self):
        text = self.report(graph=True)
        queue = text.split('Waited after all its dependencies were done')[1].split('\n\n')[0]
        self.assertIn('56s  created    n.h.terraform_data.provisioning[0]', queue)
        self.assertIn('56s  created    m.h.terraform_data.provisioning[0]', queue)
        self.assertIn('median 56s, longest 56s', queue)

    def test_waiting_for_a_slot_of_resources_that_depend_on_nothing(self):
        # Two independent volumes with a parallelism of 1: the second one waited for the first one to free the slot
        first = 'module.k.libvirt_volume.first[0]'
        second = 'module.k.libvirt_volume.second[0]'
        lines = [(0, first + ': Creating...'), (5, first + ': Creation complete after 5s [id=1]'),
                 (5, second + ': Creating...'), (10, second + ': Creation complete after 5s [id=2]')]
        queue = self.report(lines=lines, parallelism=1).split('Waited after all its dependencies were done')
        self.assertEqual(len(queue), 2, 'the wait of the second volume is not reported')
        queue = queue[1].split('\n\n')[0]
        self.assertIn('5s  created    k.libvirt_volume.second[0]', queue)
        self.assertNotIn('first', queue)  # it started with the apply: it waited for nothing

    def test_resources_that_start_with_the_apply_wait_for_nothing(self):
        lines = [(0, A + ': Creating...'), (0, B + ': Creating...'), (4, A + ': Creation complete after 4s [id=1]'),
                 (5, B + ': Creation complete after 5s [id=2]')]
        self.assertIn('none over 1 s', self.report(lines=lines))

    def test_full_names(self):
        self.assertIn(P, self.report(names='full'))

    def test_buffered_output_is_detected(self):
        # Everything is received in one block at the end, while terraform says the operations took minutes
        lines = [(0, A + ': Creating...'), (0, P + ': Creating...'),
                 (400, A + ': Creation complete after 44s [id=2]'), (400, P + ': Creation complete after 5m0s [id=5]')]
        text = self.report(lines=lines, graph=False)
        self.assertIn('WARNING: the times of 2 of 2 resources differ', text)
        self.assertIn('up to 5m56s', text)

    def test_no_timestamps(self):
        with tempfile.TemporaryDirectory() as folder:
            text = '\n'.join(x for _, x in LINES) + '\n'
            apply = load(write(folder, 'apply.log', text))
        report = '\n'.join(dr.report(apply))
        self.assertFalse(apply.has_times)
        self.assertIn('No timestamps in the input', report)
        self.assertIn('5m0s', report)
        self.assertNotIn('Critical path', report)

    def test_nothing_to_report(self):
        self.assertEqual(dr.report(dr.Apply()), ['No resource operation found.'])


class TestReplacement(unittest.TestCase):
    """create_before_destroy: the old object, deposed, is destroyed after the new one, at the same address"""
    DEPOSED = A + ' (deposed object 12345678)'
    LINES = [(0, A + ': Creating...'),
             (30, A + ': Creation complete after 30s [id=new]'),
             (30, DEPOSED + ': Destroying... [id=old]'),
             (50, DEPOSED + ': Destruction complete after 20s'),
             (52, P + ': Creating...'),  # depends on A, and starts after the old object is gone
             (60, P + ' (remote-exec): Destroying...'),  # a provisioner, not a resource
             (112, P + ': Creation complete after 1m0s [id=p]')]

    def test_the_deposed_object_is_an_operation_of_its_own(self):
        with tempfile.TemporaryDirectory() as folder:
            apply = load(write(folder, 'apply.log', '\n'.join(stamp(t) + x for t, x in self.LINES) + '\n'))
        self.assertEqual([(o.resource, o.action, o.seconds) for o in apply.operations],
                         [(A, 'Creation', 30.0), (self.DEPOSED, 'Destruction', 20.0), (P, 'Creation', 60.0)])

    def test_graph_name_is_the_resource_of_the_address(self):
        self.assertEqual(dr.graph_name(self.DEPOSED), 'module.m.module.h.libvirt_domain.domain')
        self.assertEqual(dr.graph_name(A), 'module.m.module.h.libvirt_domain.domain')
        self.assertEqual(dr.graph_name('module.m.volumes["a b"]'), 'module.m.volumes')

    def test_a_resource_does_not_wait_for_the_deposed_object_of_its_dependency(self):
        # With create_before_destroy, P (which depends on A) waits for the new A, not for the destruction of the old one
        with tempfile.TemporaryDirectory() as folder:
            apply = load(write(folder, 'apply.log', '\n'.join(stamp(t) + x for t, x in self.LINES) + '\n'))
            graph = dr.read_graph(write(folder, 'graph.dot', GRAPH))
        text = '\n'.join(dr.report(apply, graph, 3))
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertIn('m.h.libvirt_domain.domain[0]', path)
        self.assertNotIn('(deposed object 12345678)', path)
        self.assertIn('from the graph', path)
        self.assertIn('(deposed object 12345678)', text.split('Slowest resources')[1].split('\n\n')[0])

    def test_the_deposed_object_is_destroyed_after_the_new_one_and_what_depends_on_it(self):
        lines = [(0, A + ': Creating...'), (30, A + ': Creation complete after 30s [id=new]'),
                 (30, P + ': Creating...'), (90, P + ': Creation complete after 1m0s [id=p]'),
                 (90, self.DEPOSED + ': Destroying... [id=old]'), (100, self.DEPOSED + ': Destruction complete after 10s')]
        text, _ = report_of(lines, GRAPH, 3)
        path = text.split('Critical path')[1].split('\n\n')[0]
        order = [path.index(x) for x in ('m.h.libvirt_domain.domain[0]', 'm.h.terraform_data.provisioning[0]',
                                         '(deposed object 12345678)')]
        self.assertEqual(order, sorted(order))
        self.assertIn('none over 1 s', text)


def log_of(lines):
    return '\n'.join(stamp(t) + x for t, x in lines) + '\n'


def report_of(lines, graph_text=None, parallelism=10, **options):
    with tempfile.TemporaryDirectory() as folder:
        apply = load(write(folder, 'apply.log', log_of(lines)))
        graph = dr.read_graph(write(folder, 'graph.dot', graph_text)) if graph_text else None
    return '\n'.join(dr.report(apply, graph, parallelism, **options)), apply


class TestPartialApply(unittest.TestCase):
    """An apply that failed or was interrupted: the operations that started and never ended are not dropped"""
    FIRST_FAILS = [(0, 'Plan: 2 to add, 0 to change, 0 to destroy.'), (0, P + ': Creating...'),
                   (100, 'Error: remote-exec provisioner error')]
    LATER_FAILS = [(0, 'Plan: 2 to add, 0 to change, 0 to destroy.'), (0, A + ': Creating...'),
                   (44, A + ': Creation complete after 44s [id=1]'), (44, P + ': Creating...'),
                   (100, 'Error: remote-exec provisioner error')]

    def test_the_first_operation_fails(self):
        text, apply = report_of(self.FIRST_FAILS)
        self.assertNotIn('No resource operation found', text)
        self.assertEqual([o.resource for o in apply.unfinished], [P])
        self.assertIn('PARTIAL', text)
        self.assertIn('1 not finished', text)
        # It ran until the last line of the input
        not_finished = text.split('Not finished')[1].split('\n\n')[0]
        self.assertIn('1m40s  creating   m.h.terraform_data.provisioning[0]', not_finished)

    def test_what_did_not_finish_counts_in_the_times_and_the_concurrency(self):
        text, apply = report_of(self.LATER_FAILS, parallelism=2)
        self.assertIn('Resources: 1 created, 1 not finished', text)
        self.assertIn('PARTIAL', text)
        # From the start of A to the last line of the input, not to the end of A
        self.assertIn('First resource start to the last line of the input: 1m40s', text)
        # P ran from 44 s to the end: 56 s of the 100 s with one operation in flight, and the first 44 s too
        self.assertIn('at most 1 at the same time', text)
        self.assertIn('the limit of 2 was reached 0% of the time', text)
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertIn('m.h.terraform_data.provisioning[0]  (not finished)', path)

    def test_a_complete_apply_is_not_marked_partial(self):
        text, apply = report_of(LINES)
        self.assertEqual(apply.unfinished, [])
        self.assertNotIn('PARTIAL', text)
        self.assertNotIn('not finished', text)

    def test_without_timestamps_the_unfinished_operations_are_listed(self):
        with tempfile.TemporaryDirectory() as folder:
            apply = load(write(folder, 'apply.log', P + ': Creating...\n' + A + ': Creating...\n' + A +
                               ': Creation complete after 44s [id=1]\n'))
        text = '\n'.join(dr.report(apply))
        self.assertIn('PARTIAL', text)
        self.assertIn('Not finished', text)
        self.assertIn('m.h.terraform_data.provisioning[0]', text.split('Not finished')[1])

    def test_a_timings_file_with_a_start_and_no_end(self):
        events = [{'ts': '2026-12-02T10:00:00.000+00:00', 'event': 'start', 'resource': P, 'action': 'Creating'},
                  {'ts': '2026-12-02T10:01:00.000+00:00', 'event': 'start', 'resource': A, 'action': 'Creating'}]
        with tempfile.TemporaryDirectory() as folder:
            path = write(folder, 'timings.jsonl', '\n'.join(json.dumps(e) for e in events) + '\n')
            apply = dr.Apply()
            dr.build_operations(apply, dr.events_from_timings(path))
        self.assertEqual(sorted(o.resource for o in apply.unfinished), sorted([A, P]))
        text = '\n'.join(dr.report(apply))
        self.assertIn('2 not finished', text)
        # The last event is the end of the input: P ran for a minute, A for no time
        self.assertIn('1m0s  creating   m.h.terraform_data.provisioning[0]', text.split('Not finished')[1])

    def test_nothing_started_is_still_nothing(self):
        self.assertEqual(report_of([(0, 'Plan: 0 to add')])[0], 'No resource operation found.')


# Destroying: the domain D first, the volume V it uses after. In the graph, as for a creation, D depends on V.
D = 'module.m.libvirt_domain.domain[0]'
V = 'module.m.libvirt_volume.main_disk[0]'
DESTROY_GRAPH = '''digraph {
  subgraph "root" {
    "[root] module.m.libvirt_domain.domain (expand)" -> "[root] module.m.libvirt_volume.main_disk (expand)"
  }
}
'''


class TestDestruction(unittest.TestCase):
    """What is destroyed waits for what depends on it, the other way round than what is created"""
    DESTROY = [(0, 'Plan: 0 to add, 0 to change, 2 to destroy.'),
               (0, D + ': Destroying... [id=d]'), (10, D + ': Destruction complete after 10s'),
               (10, V + ': Destroying... [id=v]'), (20, V + ': Destruction complete after 10s'),
               (20, 'Apply complete! Resources: 0 added, 0 changed, 2 destroyed.')]

    def test_the_critical_path_of_a_destruction_goes_through_what_depends_on_it(self):
        text, _ = report_of(self.DESTROY, DESTROY_GRAPH)
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertIn('m.libvirt_domain.domain[0]', path)
        self.assertIn('m.libvirt_volume.main_disk[0]', path)
        self.assertLess(path.index('libvirt_domain'), path.index('libvirt_volume'))

    def test_the_wait_for_what_depends_on_it_is_not_a_wait_for_a_free_slot(self):
        text, _ = report_of(self.DESTROY, DESTROY_GRAPH)
        self.assertIn('Waits after the dependencies were done: none over 1 s', text)

    def test_a_creation_still_waits_for_what_it_depends_on(self):
        lines = [(0, V + ': Creating...'), (10, V + ': Creation complete after 10s [id=v]'),
                 (10, D + ': Creating...'), (20, D + ': Creation complete after 10s [id=d]')]
        text, _ = report_of(lines, DESTROY_GRAPH)
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertLess(path.index('libvirt_volume'), path.index('libvirt_domain'))
        self.assertIn('none over 1 s', text)

    def test_a_replacement_destroys_then_creates_the_same_resource(self):
        lines = [(0, V + ': Destroying... [id=old]'), (10, V + ': Destruction complete after 10s'),
                 (10, V + ': Creating...'), (30, V + ': Creation complete after 20s [id=new]')]
        text, _ = report_of(lines, DESTROY_GRAPH)
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertIn('10s  destroyed  m.libvirt_volume.main_disk[0]', path)
        self.assertIn('20s  created    m.libvirt_volume.main_disk[0]', path)
        self.assertIn('none over 1 s', text)


class TestDeposedAfterTheDependents(unittest.TestCase):
    """The old object is destroyed last: also after the destruction of what depended on it"""
    DEPOSED = V + ' (deposed object 12345678)'
    # The new volume exists at 30 s; its old domain, which depends on it, is destroyed until 90 s; then the old volume
    LINES = [(0, V + ': Creating...'), (30, V + ': Creation complete after 30s [id=new]'),
             (30, D + ': Destroying... [id=d]'), (90, D + ': Destruction complete after 1m0s'),
             (90, DEPOSED + ': Destroying... [id=old]'), (100, DEPOSED + ': Destruction complete after 10s')]

    def test_the_destruction_of_a_dependent_is_a_prerequisite(self):
        text, _ = report_of(self.LINES, DESTROY_GRAPH)
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertIn('m.libvirt_domain.domain[0]', path)
        self.assertLess(path.index('libvirt_domain'), path.index('(deposed object 12345678)'))
        self.assertNotIn('after the previous one ended', path)

    def test_it_did_not_wait_for_a_free_slot(self):
        text, _ = report_of(self.LINES, DESTROY_GRAPH)
        waits = text.split('Waited after all its dependencies were done')[1]
        self.assertNotIn('(deposed object 12345678)', waits)

    def test_the_new_object_alone_is_not_what_it_waited_for(self):
        # Without the domain in the apply, only the new volume is a prerequisite, and there was a wait
        lines = [self.LINES[0], self.LINES[1], self.LINES[4], self.LINES[5]]
        text, _ = report_of(lines, DESTROY_GRAPH)
        self.assertIn('(deposed object 12345678)', text.split('Waited after all its dependencies were done')[1])


class TestInputThatBeginsInTheMiddle(unittest.TestCase):
    """A log captured partway through an apply: some completions have no start"""
    LINES = [(5, A + ': Creation complete after 1m0s [id=1]'), (10, P + ': Creating...'),
             (20, P + ': Creation complete after 10s [id=2]')]

    def test_a_completion_without_a_start_is_not_an_operation_in_flight(self):
        text, _ = report_of(self.LINES)
        self.assertIn('at most 1 at the same time', text)

    def test_the_limit_is_measured_with_the_operations_that_are_known(self):
        text, _ = report_of(self.LINES, parallelism=1)
        self.assertIn('the limit of 1 was reached 100% of the time', text)

    def test_the_duration_of_what_has_no_start_is_still_listed_and_the_report_says_so(self):
        text, apply = report_of(self.LINES)
        self.assertIn('1m0s  created    m.h.libvirt_domain.domain[0]', text.split('Slowest resources')[1].split('\n\n')[0])
        self.assertIn('Resources: 2 created', text)
        self.assertIn('NOTE: 1 operation has an end and no start in the input', text)

    def test_a_complete_input_or_one_without_times_has_no_note(self):
        self.assertNotIn('NOTE', report_of(LINES)[0])
        with tempfile.TemporaryDirectory() as folder:
            apply = load(write(folder, 'apply.log', '\n'.join(x for _, x in LINES) + '\n'))
        self.assertNotIn('NOTE', '\n'.join(dr.report(apply)))


class TestPredecessors(unittest.TestCase):
    def test_a_long_operation_followed_by_two_short_ones_stays_in_the_path(self):
        # A takes 100 s, then P 1 s, then Q 1 s, one after the other, with a tolerance of 3 s
        lines = [(0, A + ': Creating...'), (100, A + ': Creation complete after 1m40s [id=1]'),
                 (100, P + ': Creating...'), (101, P + ': Creation complete after 1s [id=2]'),
                 (101, Q + ': Creating...'), (102, Q + ': Creation complete after 1s [id=3]')]
        text, _ = report_of(lines)
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertEqual([line.split()[-1] for line in path.splitlines()[1:]],
                         ['m.h.libvirt_domain.domain[0]', 'm.h.terraform_data.provisioning[0]',
                          'n.h.terraform_data.provisioning[0]'])

    def test_operations_with_the_same_time_do_not_make_a_chain(self):
        # The times of a log that was buffered: everything is received at once. Nothing started before the others, so
        # nothing is the predecessor of anything
        lines = [(0, A + ': Creating...'), (0, P + ': Creating...'), (0, Q + ': Creating...'),
                 (0, A + ': Creation complete after 10s [id=1]'), (0, P + ': Creation complete after 20s [id=2]'),
                 (0, Q + ': Creation complete after 30s [id=3]')]
        text, _ = report_of(lines)
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertEqual(len(path.splitlines()), 2)  # the title and one operation

    def test_an_operation_that_ended_after_it_is_not_its_predecessor(self):
        # B starts at 100 and ends at 101, C ends at 102: C is not what B waited for
        lines = [(0, A + ': Creating...'), (100, A + ': Creation complete after 1m40s [id=1]'),
                 (100, P + ': Creating...'), (100, Q + ': Creating...'),
                 (101, P + ': Creation complete after 1s [id=2]'), (102, Q + ': Creation complete after 2s [id=3]')]
        text, _ = report_of(lines)
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertEqual(path.count('terraform_data.provisioning'), 1)
        self.assertIn('m.h.libvirt_domain.domain[0]', path)


class TestActionInTheLines(unittest.TestCase):
    """A replaced resource has two operations: every line says which one it is"""
    LINES = [(0, A + ': Destroying... [id=old]'), (1, A + ': Destruction complete after 1s'),
             (1, A + ': Creating...'), (31, A + ': Creation complete after 30s [id=new]')]

    def test_the_destruction_and_the_creation_of_a_resource_are_told_apart(self):
        with tempfile.TemporaryDirectory() as folder:
            apply = load(write(folder, 'apply.log', '\n'.join(stamp(t) + x for t, x in self.LINES) + '\n'))
        text = '\n'.join(dr.report(apply))
        slowest = text.split('Slowest resources')[1].split('\n\n')[0]
        self.assertIn('30s  created    m.h.libvirt_domain.domain[0]', slowest)
        self.assertIn('1s  destroyed  m.h.libvirt_domain.domain[0]', slowest)
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertIn('1s  destroyed  m.h.libvirt_domain.domain[0]', path)
        self.assertIn('30s  created    m.h.libvirt_domain.domain[0]', path)


class TestFolder(unittest.TestCase):
    """--folder: what the pipelines run at the end of a build"""
    EVENTS = [{'ts': '2026-12-02T10:00:00.000+00:00', 'event': 'start', 'resource': A, 'action': 'Creating'},
              {'ts': '2026-12-02T10:00:44.000+00:00', 'event': 'complete', 'resource': A, 'action': 'Creation',
               'seconds': 44.0}]

    def timings(self, folder, name, events=None):
        text = '\n'.join(json.dumps(e) for e in (events or self.EVENTS)) + '\n'
        return write(folder, name + '-timings.jsonl', text)

    def run_main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = dr.main(list(args))
        return status, out.getvalue()

    def test_a_report_is_written_next_to_each_timings_file_and_printed(self):
        with tempfile.TemporaryDirectory() as folder:
            self.timings(folder, 'sumaform')
            self.timings(folder, 'sumaform-mirror-aws')
            write(folder, 'sumaform.log', 'not a timings file')
            status, out = self.run_main('--folder', folder, '--parallelism', '30')
            written = sorted(os.listdir(folder))
            with open(os.path.join(folder, 'sumaform-deploy-report.txt')) as f:
                content = f.read()
        self.assertEqual(status, 0)
        self.assertEqual(written, ['sumaform-deploy-report.txt', 'sumaform-mirror-aws-deploy-report.txt',
                                   'sumaform-mirror-aws-timings.jsonl', 'sumaform-timings.jsonl', 'sumaform.log'])
        self.assertIn('the limit of 30 was reached', content)
        self.assertEqual(out.count('=== deploy_report: '), 2)
        self.assertIn(content, out)

    def test_the_log_of_the_deployment_next_to_the_timings_gives_the_salt_states(self):
        prefix = P + ' (remote-exec): '
        salt = [prefix + '          ID: mgradm_install', prefix + '    Duration: 158400.5 ms',
                prefix + 'Total run time: 158.4 s']
        events = [{'ts': '2026-12-02T10:00:00.000+00:00', 'event': 'start', 'resource': P, 'action': 'Creating'},
                  {'ts': '2026-12-02T10:03:00.000+00:00', 'event': 'complete', 'resource': P, 'action': 'Creation',
                   'seconds': 180.0}]
        with tempfile.TemporaryDirectory() as folder:
            self.timings(folder, 'sumaform', events)
            write(folder, 'sumaform.log', '\n'.join(salt) + '\n')  # a log has no timestamps in the pipelines
            self.timings(folder, 'other', events)  # no other.log: no Salt for this one, and no error
            status, out = self.run_main('--folder', folder)
            with open(os.path.join(folder, 'sumaform-deploy-report.txt')) as f:
                with_salt = f.read()
            with open(os.path.join(folder, 'other-deploy-report.txt')) as f:
                without_salt = f.read()
        self.assertEqual(status, 0)
        self.assertIn('2m38s  mgradm_install', with_salt)
        self.assertIn('provisioning 3m0s, of which 22s outside Salt', with_salt)
        # The times come from the timings file, the log only adds the Salt
        self.assertIn('First resource start to last resource end: 3m0s', with_salt)
        self.assertNotIn('Salt highstates', without_salt)
        self.assertEqual(out.count('Apply report'), 2)

    def test_nothing_to_do_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as folder:
            write(folder, 'sumaform.log', 'text')
            status, out = self.run_main('--folder', folder)
            self.assertEqual(os.listdir(folder), ['sumaform.log'])
        self.assertEqual(status, 0)
        self.assertIn('no *-timings.jsonl', out)
        # A folder that does not exist is the same: the build did not get as far as a deployment
        self.assertEqual(self.run_main('--folder', '/does/not/exist')[0], 0)

    def test_a_broken_file_does_not_hide_the_others(self):
        with tempfile.TemporaryDirectory() as folder:
            write(folder, 'a-timings.jsonl', 'not json\n{"ts":\n')
            self.timings(folder, 'b')
            status, out = self.run_main('--folder', folder)
            written = sorted(os.listdir(folder))
        self.assertEqual(status, 1)
        self.assertIn('deploy_report failed for', out)
        self.assertIn('a-timings.jsonl', out.split('deploy_report failed for')[1].split('\n')[0])
        self.assertIn('Apply report', out)  # the second file
        self.assertEqual(written, ['a-timings.jsonl', 'b-deploy-report.txt', 'b-timings.jsonl'])

    def test_folder_cannot_be_mixed_with_the_other_inputs(self):
        with contextlib.redirect_stderr(io.StringIO()):
            for other in ('--timings', '--log', '--graph'):
                with self.assertRaises(SystemExit):
                    dr.main(['--folder', '.', other, 'x'])


# Two instances of a module (a count or a for_each), each with a domain and a provisioning that depends on it
H0 = 'module.m.module.h[0].libvirt_domain.domain[0]'
H1 = 'module.m.module.h[1].libvirt_domain.domain[0]'
HA = 'module.m.module.h["a"].libvirt_domain.domain[0]'
HB = 'module.m.module.h["b"].libvirt_domain.domain[0]'
INSTANCES_GRAPH = '''digraph {
  subgraph "root" {
    "[root] module.m.module.h.terraform_data.provisioning (expand)" -> "[root] module.m.module.h.libvirt_domain.domain (expand)"
  }
}
'''


def prov(domain):
    return domain.replace('libvirt_domain.domain', 'terraform_data.provisioning')


class TestRetries(unittest.TestCase):
    """The salt-shaker pipeline retries the provisioning: the timings file is appended to, a resource starts twice"""
    LINES = [(0, P + ': Creating...'), (120, P + ': Creating...'),
             (180, P + ': Creation complete after 1m0s [id=1]')]

    def test_the_first_attempt_is_kept(self):
        text, apply = report_of(self.LINES)
        self.assertEqual(len(apply.retried), 1)
        self.assertEqual(apply.retried[0].end - apply.retried[0].start, 120)  # it ended when the second one started
        # From the start of the first attempt, not of the second one
        self.assertIn('First resource start to last resource end: 3m0s', text)

    def test_the_report_says_that_an_attempt_was_started_again(self):
        text, _ = report_of(self.LINES)
        self.assertIn('NOTE: 1 attempt', text)
        self.assertIn('started again', text)
        attempts = text.split('Retried attempts')[1].split('\n\n')[0]
        self.assertIn('2m0s', attempts)
        self.assertIn('m.h.terraform_data.provisioning[0]', attempts)
        self.assertIn('Resources: 1 created', text)

    def test_the_attempts_are_in_the_critical_path(self):
        text, _ = report_of(self.LINES)
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertEqual(path.count('m.h.terraform_data.provisioning[0]'), 2)
        self.assertIn('(not finished: started again)', path)

    def test_several_retries(self):
        lines = [(0, P + ': Creating...'), (60, P + ': Creating...'), (100, P + ': Creating...'),
                 (130, P + ': Creation complete after 30s [id=1]')]
        text, apply = report_of(lines)
        self.assertEqual([o.end - o.start for o in apply.retried], [60, 40])
        self.assertIn('NOTE: 2 attempts', text)

    def test_without_a_retry_there_is_no_note(self):
        text, apply = report_of(LINES)
        self.assertEqual(apply.retried, [])
        self.assertNotIn('started again', text)


class TestModuleInstances(unittest.TestCase):
    """The graph has no index: the instances of a module must not be taken for each other"""
    def test_the_dependency_is_in_the_same_instance_of_the_module(self):
        lines = [(0, H0 + ': Creating...'), (5, H0 + ': Creation complete after 5s [id=0]'),
                 (0, H1 + ': Creating...'), (9, H1 + ': Creation complete after 9s [id=1]'),
                 (10, prov(H0) + ': Creating...'), (20, prov(H0) + ': Creation complete after 10s [id=2]')]
        text, _ = report_of(lines, INSTANCES_GRAPH)
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertIn('m.h[0].libvirt_domain.domain[0]', path)
        self.assertNotIn('h[1]', path)
        waits = text.split('Waited after all its dependencies were done')[1]
        self.assertIn('5s', waits.splitlines()[1])

    def test_the_dependency_is_in_the_same_instance_of_a_module_with_keys(self):
        lines = [(0, HA + ': Creating...'), (10, HA + ': Creation complete after 10s [id=a]'),
                 (0, HB + ': Creating...'), (30, HB + ': Creation complete after 30s [id=b]'),
                 (40, prov(HA) + ': Creating...'), (50, prov(HA) + ': Creation complete after 10s [id=pa]')]
        text, _ = report_of(lines, INSTANCES_GRAPH)
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertIn('h["a"].libvirt_domain', path)
        self.assertNotIn('h["b"]', path)
        waits = text.split('Waited after all its dependencies were done')[1]
        self.assertIn('30s', waits.splitlines()[1])

    def test_instances_of_other_modules_are_still_dependencies(self):
        # The dependency is in another module: nothing to compare, what the graph says is kept
        other = 'module.k.libvirt_volume.v[0]'
        graph = INSTANCES_GRAPH.replace('}\n}', '    "[root] module.m.module.h.libvirt_domain.domain (expand)" -> '
                                        '"[root] module.k.libvirt_volume.v (expand)"\n  }\n}')
        lines = [(0, other + ': Creating...'), (4, other + ': Creation complete after 4s [id=v]'),
                 (4, H0 + ': Creating...'), (9, H0 + ': Creation complete after 5s [id=0]')]
        text, _ = report_of(lines, graph)
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertIn('k.libvirt_volume.v[0]', path)
        self.assertIn('m.h[0].libvirt_domain.domain[0]', path)

    def test_compatible_instances(self):
        compatible = dr.compatible_modules
        self.assertTrue(compatible(H0, prov(H0)))
        self.assertFalse(compatible(H0, H1))
        self.assertFalse(compatible(HA, HB))
        self.assertTrue(compatible(HA, prov(HA)))
        self.assertTrue(compatible(A, P))  # no index
        self.assertTrue(compatible(H0, 'module.k.libvirt_volume.v[0]'))  # not the same module
        self.assertTrue(compatible('module.m.module.h[0].module.g[1].x.y[0]', 'module.m.module.h[0].module.z[2].x.y[0]'))
        self.assertFalse(compatible('module.m.module.h[0].module.g[1].x.y[0]', 'module.m.module.h[0].module.g[2].x.y[0]'))


class TestOperationsWithTheSameTime(unittest.TestCase):
    """The times of a log have a resolution of one second: a fast resource starts and ends at the same time"""
    def peak(self, lines, parallelism=10):
        text, _ = report_of(lines, parallelism=parallelism)
        return text.split('at most ')[1].split(' ')[0]

    def test_one_resource_that_starts_and_ends_at_the_same_time(self):
        self.assertEqual(self.peak([(5, A + ': Creating...'), (5, A + ': Creation complete after 0s [id=1]')]), '1')

    def test_a_fast_resource_during_a_longer_one(self):
        lines = [(0, B + ': Creating...'), (5, A + ': Creating...'), (5, A + ': Creation complete after 0s [id=1]'),
                 (10, B + ': Creation complete after 10s [id=2]')]
        self.assertEqual(self.peak(lines), '2')

    def test_fast_resources_of_the_same_second_do_not_add_up(self):
        # Ten resources that take no time, one after the other during the same second, and one that lasts: at most 2
        lines = [(0, B + ': Creating...')]
        for i in range(10):
            resource = 'module.m.libvirt_volume.v[%d]' % i
            lines += [(5, resource + ': Creating...'), (5, resource + ': Creation complete after 0s [id=%d]' % i)]
        lines.append((10, B + ': Creation complete after 10s [id=b]'))
        self.assertEqual(self.peak(lines), '2')

    def test_a_fast_resource_needs_a_free_slot(self):
        # Two resources last until 10 s, with a limit of 2: the fast one of 5 s ran in a slot that was just freed
        lines = [(0, B + ': Creating...'), (0, C + ': Creating...'), (5, A + ': Creating...'),
                 (5, A + ': Creation complete after 0s [id=1]'), (10, B + ': Creation complete after 10s [id=2]'),
                 (10, C + ': Creation complete after 10s [id=3]')]
        self.assertEqual(self.peak(lines, parallelism=2), '2')
        self.assertEqual(self.peak(lines, parallelism=3), '3')

    def test_what_ends_when_another_starts_is_not_an_overlap(self):
        lines = [(0, B + ': Creating...'), (10, B + ': Creation complete after 10s [id=1]'),
                 (10, A + ': Creating...'), (20, A + ': Creation complete after 10s [id=2]')]
        self.assertEqual(self.peak(lines), '1')

    def test_the_time_at_the_limit_is_not_changed_by_a_fast_resource(self):
        lines = [(0, B + ': Creating...'), (5, A + ': Creating...'), (5, A + ': Creation complete after 0s [id=1]'),
                 (10, B + ': Creation complete after 10s [id=2]')]
        text, _ = report_of(lines, parallelism=1)
        self.assertIn('the limit of 1 was reached 100% of the time', text)


class TestDestructionAfterAModification(unittest.TestCase):
    """What is destroyed also waits for the dependent that is modified to stop using it"""
    LINES = [(0, D + ': Modifying... [id=d]'), (90, D + ': Modifications complete after 1m30s [id=d]'),
             (90, V + ': Destroying... [id=v]'), (100, V + ': Destruction complete after 10s')]

    def test_the_modification_of_the_dependent_is_a_prerequisite(self):
        text, _ = report_of(self.LINES, DESTROY_GRAPH)
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertIn('m.libvirt_domain.domain[0]', path)
        self.assertLess(path.index('libvirt_domain'), path.index('libvirt_volume'))

    def test_it_is_not_a_wait_for_a_free_slot(self):
        text, _ = report_of(self.LINES, DESTROY_GRAPH)
        self.assertIn('Waits after the dependencies were done: none over 1 s', text)

    def test_a_modification_after_the_destruction_does_not_hide_a_wait(self):
        # The dependent is modified after the volume it used was destroyed and replaced: not a prerequisite
        lines = [(0, D + ': Creating...'), (1, D + ': Creation complete after 1s [id=d]'),
                 (50, V + ': Destroying... [id=v]'), (60, V + ': Destruction complete after 10s'),
                 (60, D + ': Modifying... [id=d]'), (100, D + ': Modifications complete after 40s [id=d]')]
        text, _ = report_of(lines, DESTROY_GRAPH)
        waits = text.split('Waited after all its dependencies were done')[1]
        self.assertIn('libvirt_volume', waits)


class TestTimingsWinOverTheLog(unittest.TestCase):
    """With a timings file, the log next to it is read for its Salt output only: its times are not the ones to use"""
    def run_analyse(self, log_text):
        events = [{'ts': '2026-12-02T10:00:00.000+00:00', 'event': 'start', 'resource': A, 'action': 'Creating'},
                  {'ts': '2026-12-02T10:00:44.000+00:00', 'event': 'complete', 'resource': A, 'action': 'Creation',
                   'seconds': 44.0},
                  {'ts': '2026-12-02T10:00:44.000+00:00', 'event': 'start', 'resource': P, 'action': 'Creating'}]
        with tempfile.TemporaryDirectory() as folder:
            timings = write(folder, 'sumaform-timings.jsonl', '\n'.join(json.dumps(e) for e in events) + '\n')
            log = write(folder, 'sumaform.log', log_text)
            return '\n'.join(dr.analyse(timings, log, None, None, 10, 5, False))

    def log(self):
        prefix = '[2026-12-02T10:30:00Z] ' + P + ' (remote-exec): '
        return '\n'.join(['[2026-12-02T10:30:00Z] Plan: 2 to add, 0 to change, 0 to destroy.',
                           prefix + '          ID: mgradm_install', prefix + '    Duration: 158400.5 ms',
                           prefix + 'Total run time: 158.4 s',
                           '[2026-12-02T10:40:00Z] Apply complete! Resources: 2 added, 0 changed, 0 destroyed.']) + '\n'

    def test_the_times_of_the_log_do_not_extend_what_did_not_finish(self):
        text = self.run_analyse(self.log())
        # P started at 44 s and the timings file ends there: it ran for no time, not until the log at 30 minutes
        not_finished = text.split('Not finished')[1].split('\n\n')[0]
        self.assertIn('0s  creating   m.h.terraform_data.provisioning[0]', not_finished)
        self.assertIn('First resource start to the last line of the input: 44s', text)

    def test_the_plan_and_the_end_of_the_log_are_not_used(self):
        self.assertNotIn('From the plan to "Apply complete"', self.run_analyse(self.log()))

    def test_the_salt_output_of_the_log_is_still_used(self):
        self.assertIn('2m38s  mgradm_install', self.run_analyse(self.log()))

    def test_a_log_alone_still_gives_its_times(self):
        with tempfile.TemporaryDirectory() as folder:
            log = write(folder, 'apply.log', self.log())
            text = '\n'.join(dr.analyse(None, log, None, None, 10, 5, False))
        self.assertNotIn('No timestamps', text)


# The Feilong and ssh backends have no count on their provisioning: no index in the address
S390 = 'module.m.module.s390_minion[0]'
S390_PROVISIONING = S390 + '.terraform_data.provisioning'


def salt_lines(resource, states, total=None):
    """The output of a highstate printed by the provisioner of resource: states is [(id, milliseconds)]"""
    prefix = resource + ' (remote-exec): '
    lines = []
    for state, milliseconds in states:
        lines += [prefix + '          ID: ' + state, prefix + '    Duration: %s ms' % milliseconds]
    if total is not None:
        lines.append(prefix + 'Total run time: %s s' % total)
    return lines


class TestProvisioningWithoutAnIndex(unittest.TestCase):
    def apply_of(self, lines):
        with tempfile.TemporaryDirectory() as folder:
            return load(write(folder, 'apply.log', '\n'.join(lines) + '\n'))

    def test_the_salt_output_of_an_unindexed_provisioning_is_read(self):
        apply = self.apply_of(salt_lines(S390_PROVISIONING, [('install', 120000.0)], 120))
        self.assertEqual(list(apply.salt), [(S390, '')])
        self.assertEqual(apply.salt[(S390, '')]['states'], [(120.0, 'install')])

    def test_the_indexed_hosts_keep_their_identity(self):
        lines = (salt_lines(P, [('a', 1000.0)]) + salt_lines(P.replace('[0]', '[1]'), [('b', 2000.0)]) +
                 salt_lines(S390_PROVISIONING, [('c', 3000.0)]))
        apply = self.apply_of(lines)
        self.assertEqual(sorted(apply.salt), sorted([(P[:-len('.terraform_data.provisioning[0]')], '0'),
                                                     (P[:-len('.terraform_data.provisioning[0]')], '1'),
                                                     (S390, '')]))

    def test_the_report_shows_the_host_without_an_index_in_its_name(self):
        text = '\n'.join(dr.salt_section(self.apply_of(salt_lines(S390_PROVISIONING, [('install', 120000.0)])).salt))
        self.assertIn('m.s390_minion[0]: 1 states, 2m0s', text)
        self.assertNotIn('[]', text)

    def test_an_unindexed_host_never_gets_an_empty_index_in_its_name(self):
        # Not a real case: an unindexed provisioning and an indexed one in the same module
        lines = salt_lines(S390_PROVISIONING, [('a', 1000.0)]) + salt_lines(S390_PROVISIONING + '[1]', [('b', 2000.0)])
        text = '\n'.join(dr.salt_section(self.apply_of(lines).salt))
        self.assertNotIn('[]', text)
        self.assertIn('m.s390_minion[0][1]: 1 states', text)

    def test_the_provisioning_time_of_an_unindexed_host_is_found(self):
        lines = [(0, S390_PROVISIONING + ': Creating...'), (180, S390_PROVISIONING + ': Creation complete after 3m0s [id=1]')]
        with tempfile.TemporaryDirectory() as folder:
            apply = load(write(folder, 'apply.log', log_of(lines) + '\n'.join(salt_lines(
                S390_PROVISIONING, [('install', 120000.0)], 120)) + '\n'))
        text = '\n'.join(dr.report(apply))
        self.assertIn('provisioning 3m0s, of which 1m0s outside Salt', text)

    def test_the_provisioning_time_is_not_taken_from_another_host(self):
        other = 'module.m.module.other[0].terraform_data.provisioning'
        ops = [dr.Operation(other, 'Creation')]
        ops[0].done, ops[0].seconds = True, 99.0
        self.assertIsNone(dr.provisioning_seconds((S390, ''), ops))
        self.assertEqual(dr.provisioning_seconds(('module.m.module.other[0]', ''), ops), 99.0)


class TestARetryFollowsItsFirstAttempt(unittest.TestCase):
    """With the graph, the retry of a resource waited for the attempt before it, not for a free slot"""
    LINES = [(0, A + ': Creating...'), (10, A + ': Creation complete after 10s [id=1]'),
             (10, P + ': Creating...'), (130, P + ': Creating...'),
             (190, P + ': Creation complete after 1m0s [id=2]')]

    def test_the_first_attempt_is_in_the_critical_path(self):
        text, _ = report_of(self.LINES, GRAPH)
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertEqual(path.count('m.h.terraform_data.provisioning[0]'), 2)
        self.assertIn('2m0s  creating', path)

    def test_it_is_not_a_wait_for_a_free_slot(self):
        text, _ = report_of(self.LINES, GRAPH)
        self.assertIn('Waits after the dependencies were done: none over 1 s', text)

    def test_only_an_attempt_before_is_a_prerequisite(self):
        lines = [(0, A + ': Creating...'), (10, A + ': Creation complete after 10s [id=1]'),
                 (10, P + ': Creating...'), (60, P + ': Creating...'), (130, P + ': Creating...'),
                 (190, P + ': Creation complete after 1m0s [id=2]')]
        _, apply = report_of(lines, GRAPH)
        first, second = apply.retried
        third = [o for o in apply.operations if o.resource == P][0]
        prerequisites = dr.Prerequisites(apply.operations + apply.retried, self.graph())
        self.assertNotIn(second, prerequisites.of(first))
        self.assertNotIn(third, prerequisites.of(first))
        self.assertIn(first, prerequisites.of(second))
        self.assertNotIn(third, prerequisites.of(second))
        self.assertIn(second, prerequisites.of(third))

    def graph(self):
        with tempfile.TemporaryDirectory() as folder:
            return dr.read_graph(write(folder, 'graph.dot', GRAPH))

    def test_without_the_graph_nothing_changes(self):
        text, _ = report_of(self.LINES)
        path = text.split('Critical path')[1].split('\n\n')[0]
        self.assertEqual(path.count('m.h.terraform_data.provisioning[0]'), 2)


class TestSaltOfACutLog(unittest.TestCase):
    """A log captured during a provisioning has Salt durations, and no line of terraform about an operation"""
    def test_the_salt_section_is_kept(self):
        with tempfile.TemporaryDirectory() as folder:
            apply = load(write(folder, 'apply.log', '\n'.join(salt_lines(P, [('mgradm_install', 158400.5)], 158.4)) + '\n'))
        lines = dr.report(apply)
        self.assertEqual(lines[0], 'No resource operation found.')
        text = '\n'.join(lines)
        self.assertIn('Salt highstates (1 hosts', text)
        self.assertIn('2m38s  mgradm_install', text)

    def test_nothing_at_all_is_still_nothing(self):
        self.assertEqual(dr.report(dr.Apply()), ['No resource operation found.'])
        with tempfile.TemporaryDirectory() as folder:
            apply = load(write(folder, 'apply.log', 'some text\n'))
        self.assertEqual(dr.report(apply), ['No resource operation found.'])


class TestSaltOfARetriedProvisioning(unittest.TestCase):
    """The Salt of all the attempts is in the log: it cannot be taken away from the time of the last one"""
    def lines(self, retried):
        events = [{'ts': '2026-12-02T10:00:00.000+00:00', 'event': 'start', 'resource': P, 'action': 'Creating'}]
        if retried:
            events.append({'ts': '2026-12-02T10:01:00.000+00:00', 'event': 'start', 'resource': P, 'action': 'Creating'})
        events.append({'ts': '2026-12-02T10:02:40.000+00:00', 'event': 'complete', 'resource': P,
                       'action': 'Creation', 'seconds': 100.0})
        # 50 s of Salt before the retry, 60 s during the attempt that succeeded
        salt = salt_lines(P, [('before', 50000.0)], 50) + salt_lines(P, [('after', 60000.0)], 60)
        with tempfile.TemporaryDirectory() as folder:
            timings = write(folder, 'sumaform-timings.jsonl', '\n'.join(json.dumps(e) for e in events) + '\n')
            log = write(folder, 'sumaform.log', '\n'.join(salt) + '\n')
            return '\n'.join(dr.analyse(timings, log, None, None, 10, 5, False))

    def test_no_time_outside_salt_for_a_retried_provisioning(self):
        text = self.lines(retried=True)
        self.assertNotIn('outside Salt', text)
        self.assertIn('provisioning 1m40s', text)
        self.assertIn('retried', text.split('Salt highstates')[1].split('\n\n')[0])

    def test_the_time_outside_salt_is_given_without_a_retry(self):
        text = self.lines(retried=False)
        self.assertIn('provisioning 1m40s, of which 0s outside Salt', text)


class TestGraphFiles(unittest.TestCase):
    EVENTS = TestFolder.EVENTS

    def timings(self, folder, name='sumaform'):
        return write(folder, name + '-timings.jsonl', '\n'.join(json.dumps(e) for e in self.EVENTS) + '\n')

    def gzipped(self, folder, name, text=GRAPH):
        path = os.path.join(folder, name)
        with gzip.open(path, 'wt') as f:
            f.write(text)
        return path

    def test_a_gzipped_graph_is_read_like_a_plain_one(self):
        with tempfile.TemporaryDirectory() as folder:
            plain = dr.read_graph(write(folder, 'graph.dot', GRAPH))
            by_suffix = dr.read_graph(self.gzipped(folder, 'graph.dot.gz'))
            by_content = dr.read_graph(self.gzipped(folder, 'graph-without-the-suffix'))
        self.assertTrue(plain)
        self.assertEqual(by_suffix, plain)
        self.assertEqual(by_content, plain)

    def test_a_graph_next_to_the_timings_is_used_by_the_folder_mode(self):
        for name, make in (('sumaform-graph.dot.gz', lambda f, n: self.gzipped(f, n)),
                           ('sumaform-graph.dot', lambda f, n: write(f, n, GRAPH))):
            with tempfile.TemporaryDirectory() as folder:
                self.timings(folder)
                make(folder, name)
                dr.main(['--folder', folder])
                with open(os.path.join(folder, 'sumaform-deploy-report.txt')) as f:
                    text = f.read()
            self.assertIn('(from the graph)', text, name)

    def test_without_a_graph_the_report_is_as_before(self):
        with tempfile.TemporaryDirectory() as folder:
            self.timings(folder)
            self.assertEqual(dr.main(['--folder', folder]), 0)
            with open(os.path.join(folder, 'sumaform-deploy-report.txt')) as f:
                text = f.read()
        self.assertIn('add --graph to tell', text)
        self.assertNotIn('graph could not be read', text)

    def test_the_compressed_graph_comes_first(self):
        with tempfile.TemporaryDirectory() as folder:
            self.timings(folder)
            self.gzipped(folder, 'sumaform-graph.dot.gz')
            write(folder, 'sumaform-graph.dot', 'not a graph')
            dr.main(['--folder', folder])
            with open(os.path.join(folder, 'sumaform-deploy-report.txt')) as f:
                text = f.read()
        self.assertIn('(from the graph)', text)
        self.assertNotIn('graph could not be read', text)

    def test_a_broken_graph_does_not_stop_the_report(self):
        for content in (b'not gzip at all', b'\x1f\x8b\x08\x00broken', b''):
            with tempfile.TemporaryDirectory() as folder:
                self.timings(folder)
                with open(os.path.join(folder, 'sumaform-graph.dot.gz'), 'wb') as f:
                    f.write(content)
                status = dr.main(['--folder', folder])
                with open(os.path.join(folder, 'sumaform-deploy-report.txt')) as f:
                    text = f.read()
            self.assertEqual(status, 0, content)
            self.assertIn('Apply report', text)
            self.assertIn('NOTE: the graph', text)
            self.assertIn('could not be read', text)
            self.assertIn('add --graph to tell', text)  # the report is the one without a graph

    def test_a_graph_without_any_dependency_is_not_used(self):
        with tempfile.TemporaryDirectory() as folder:
            self.timings(folder)
            write(folder, 'sumaform-graph.dot', 'digraph {\n}\n')
            dr.main(['--folder', folder])
            with open(os.path.join(folder, 'sumaform-deploy-report.txt')) as f:
                text = f.read()
        self.assertIn('NOTE: the graph', text)
        self.assertIn('add --graph to tell', text)

    def test_the_option_graph_takes_a_gzipped_file_and_a_missing_one_is_a_note(self):
        with tempfile.TemporaryDirectory() as folder:
            timings = self.timings(folder)
            graph = self.gzipped(folder, 'graph.dot.gz')
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                dr.main(['--timings', timings, '--graph', graph])
                dr.main(['--timings', timings, '--graph', os.path.join(folder, 'does-not-exist.dot')])
        text = out.getvalue()
        self.assertEqual(text.count('(from the graph)'), 1)
        self.assertEqual(text.count('NOTE: the graph'), 1)


class TestSalt(unittest.TestCase):
    def salt_report(self):
        prefix = P.replace('terraform_data.provisioning[0]', '') + 'terraform_data.provisioning[0] (remote-exec): '
        host2 = Q + ' (remote-exec): '
        lines = [prefix + '          ID: mgradm_install', prefix + '    Function: cmd.run',
                 prefix + '      Result: True', prefix + '    Duration: 158400.5 ms',
                 prefix + '          ID: cobbler_restart',
                 prefix + '     Comment: Attempt 1: Returned a result of "False", with the following comment:',
                 prefix + '    Duration: 11210.4 ms',
                 prefix + 'Total run time: 169.611 s',
                 host2 + '          ID: refresh_repos', host2 + '    Duration: 3000.0 ms']
        with tempfile.TemporaryDirectory() as folder:
            apply = load(write(folder, 'apply.log', '\n'.join(stamp(0) + x for x in lines) + '\n'))
        return apply, dr.salt_section(apply.salt, top=3, hosts=1)

    def test_slowest_states_and_retries(self):
        apply, lines = self.salt_report()
        text = '\n'.join(lines)
        self.assertIn('2 hosts, the slowest 1 shown', text)
        self.assertIn('m.h: 2 states, 2m50s', text)
        self.assertIn('2m38s  mgradm_install', text)
        self.assertIn('11s  cobbler_restart', text)
        self.assertIn('1 more hosts, from 3s to 3s', text)
        self.assertIn('cobbler_restart on m.h (1)', text)

    def test_hosts_are_the_instances_of_the_provisioned_resources(self):
        apply, _ = self.salt_report()
        self.assertEqual(sorted(apply.salt), [('module.m.module.h', '0'), ('module.n.module.h', '0')])

    def salt_apply(self, lines):
        with tempfile.TemporaryDirectory() as folder:
            return load(write(folder, 'apply.log', '\n'.join(stamp(0) + x for x in lines) + '\n'))

    def test_the_instances_of_a_host_with_a_quantity_are_not_mixed_up(self):
        # A module with quantity 2 has provisioning[0] and provisioning[1], and they run at the same time
        p0, p1 = (P.replace('[0]', '[%d]' % i) + ' (remote-exec): ' for i in (0, 1))
        apply = self.salt_apply([p0 + '          ID: state_a', p1 + '          ID: state_b',
                                 p0 + '    Duration: 1000.0 ms', p1 + '    Duration: 2000.0 ms',
                                 p0 + '          ID: state_c', p0 + '    Duration: 500.0 ms'])
        self.assertEqual(sorted(apply.salt), [('module.m.module.h', '0'), ('module.m.module.h', '1')])
        self.assertEqual(apply.salt[('module.m.module.h', '0')]['states'], [(1.0, 'state_a'), (0.5, 'state_c')])
        self.assertEqual(apply.salt[('module.m.module.h', '1')]['states'], [(2.0, 'state_b')])
        text = '\n'.join(dr.salt_section(apply.salt))
        self.assertIn('m.h[0]: 2 states, 2s', text)  # with several instances, the report says which one
        self.assertIn('m.h[1]: 1 states, 2s', text)

    def test_the_index_of_the_instance_is_not_shown_for_a_single_one(self):
        apply, lines = self.salt_report()
        self.assertIn('m.h: 2 states, 2m50s', '\n'.join(lines))
        self.assertNotIn('m.h[0]', '\n'.join(lines))

    def test_the_instances_of_a_module_with_a_key_are_hosts_of_their_own(self):
        x, y = (P.replace('module.m.', 'module.m["%s"].' % key) + ' (remote-exec): ' for key in 'xy')
        apply = self.salt_apply([x + '          ID: one', y + '          ID: two',
                                 x + '    Duration: 1000.0 ms', y + '    Duration: 3000.0 ms'])
        self.assertEqual(len(apply.salt), 2)
        text = '\n'.join(dr.salt_section(apply.salt))
        self.assertIn('m["y"].h: 1 states, 3s', text)
        self.assertIn('m["x"].h: 1 states, 1s', text)


    def test_a_state_of_several_highstates_is_listed_once_with_its_runs(self):
        # A host is prepared by a first highstate, then configured by the real one: the same states run twice
        p0 = P + ' (remote-exec): '
        apply = self.salt_apply([p0 + '          ID: timezone_package', p0 + '    Duration: 2000.0 ms',
                                 p0 + 'Total run time: 2.5 s',
                                 p0 + '          ID: timezone_package', p0 + '    Duration: 3000.0 ms',
                                 p0 + '          ID: other', p0 + '    Duration: 1000.0 ms',
                                 p0 + 'Total run time: 4.5 s'])
        text = '\n'.join(dr.salt_section(apply.salt))
        self.assertIn('m.h: 3 states, 6s, 2 highstates', text)
        self.assertIn('5s  timezone_package (2 runs)', text)
        self.assertIn('1s  other', text)
        self.assertNotIn('1s  other (', text)

    def test_the_time_outside_salt_is_the_provisioning_minus_the_highstates(self):
        p0 = P + ' (remote-exec): '
        lines = [(0, P + ': Creating...'), (0, p0 + '          ID: a'), (0, p0 + '    Duration: 60000.0 ms'),
                 (0, p0 + 'Total run time: 60.0 s'), (100, P + ': Creation complete after 1m40s [id=1]')]
        with tempfile.TemporaryDirectory() as folder:
            apply = load(write(folder, 'apply.log', '\n'.join(stamp(t) + x for t, x in lines) + '\n'))
        text = '\n'.join(dr.report(apply))
        self.assertIn('m.h: 1 states, 1m0s, 1 highstate; provisioning 1m40s, of which 40s outside Salt', text)
        # Without the operation of the provisioning (a log that is cut), the line says no more than it knows
        only_salt = '\n'.join(dr.salt_section(apply.salt))
        self.assertIn('m.h: 1 states, 1m0s, 1 highstate', only_salt)
        self.assertNotIn('outside Salt', only_salt)

    def test_five_states_of_each_host_by_default(self):
        p0 = P + ' (remote-exec): '
        lines = []
        for i in range(8):
            lines += [p0 + '          ID: state_%d' % i, p0 + '    Duration: %d.0 ms' % ((i + 1) * 1000)]
        text = '\n'.join(dr.salt_section(self.salt_apply(lines).salt))
        self.assertEqual(sum(1 for line in text.splitlines() if line.strip().endswith(tuple('state_%d' % i for i in range(8)))), 5)
        self.assertIn('8s  state_7', text)
        self.assertNotIn('state_2', text)
        self.assertEqual(len(dr.salt_section(self.salt_apply(lines).salt, top=8)), 1 + 1 + 8)


if __name__ == '__main__':
    unittest.main()
