"""球幕调光发单服务 —— 档位约束求解内核。

业务约束全部是 *差分约束*（difference constraints）：

    每条接缝 (a, b, dmin, dmax)，差值定义为「第二台减第一台」：
        dmin <= x_b - x_a <= dmax

    每台投影机的可调档位是整数闭区间 [lo, hi]；已发工单的档位被固定为 f。

把每个不等式写成  x_v - x_u <= w  形式的有向边  u -> v (权 w)：

    x_b - x_a <= dmax            => 边 a -> b, 权 dmax
    x_b - x_a >= dmin
        <=> x_a - x_b <= -dmin   => 边 b -> a, 权 -dmin
    x_i <= hi_i                  => 引入基准点 Z(取值 0)，边 Z -> i, 权 hi_i
    x_i >= lo_i  <=> 0 - x_i <= -lo_i
                                 => 边 i -> Z, 权 -lo_i
    已发固定 x_i = f             => 用 [f, f] 替换 [lo_i, hi_i]，
                                   即边 Z -> i 权 f、边 i -> Z 权 -f。

系统有整数解 当且仅当 图中不存在负权环（差分约束矩阵是全幺模的，
整数右端项下存在整数解）。Bellman-Ford 既做负环检测，又给出最短路界：

    d(Z, m) 是 x_m 的最紧上界 U；
    d(m, Z) 是 m 到 Z 的最短路，则 x_m >= -d(m, Z)，即最紧下界 L。

因此某台未发单机器在当前所有已发档位固定时的「可行档位集合」恰为
整数闭区间 [L, U]，离当前档位最近的可行档就是 clamp(current, L, U)。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Sequence


@dataclass(frozen=True)
class Projector:
    machine_no: int
    lo: int
    hi: int


@dataclass(frozen=True)
class Seam:
    a: int          # 第一台机号
    b: int          # 第二台机号
    dmin: int       # 允许差值闭区间下端（x_b - x_a）
    dmax: int       # 允许差值闭区间上端
    id: Optional[int] = None
    ordinal: Optional[int] = None
    version: int = 1


@dataclass(frozen=True)
class Edge:
    u: int
    v: int
    w: int
    desc: str = ""


@dataclass
class System:
    n: int
    edges: list[Edge]
    labels: list[str]
    index: dict[int, int]
    ground: int


@dataclass
class IntervalResult:
    lo: int
    hi: int
    feasible: bool
    cycle: Optional[list[dict]] = None


@dataclass
class Choice:
    gear: int
    lo: int
    hi: int
    distance: int


def _label_machine(machine_no: int) -> str:
    return f"机号{machine_no}"


def build_system(
    projectors: Sequence[Projector] | dict[int, Projector],
    seams: Sequence[Seam],
    fixed: dict[int, int],
) -> System:
    """构造差分约束图。

    projectors 可以是序列或以机号为键的字典；fixed 是已发工单的固定档位。
    """
    if isinstance(projectors, dict):
        plist = list(projectors.values())
    else:
        plist = list(projectors)

    nos = [p.machine_no for p in plist]
    if len(set(nos)) != len(nos):
        raise ValueError("projector machine_no duplicated")
    index = {no: i for i, no in enumerate(nos)}
    ground = len(nos)
    n = ground + 1

    labels = [_label_machine(no) for no in nos] + ["基准点Z(=0)"]
    edges: list[Edge] = []

    for p in plist:
        i = index[p.machine_no]
        if p.machine_no in fixed:
            f = int(fixed[p.machine_no])
            edges.append(Edge(ground, i, f, f"已发固定：{labels[i]}={f}（上界 x≤{f}）"))
            edges.append(Edge(i, ground, -f, f"已发固定：{labels[i]}={f}（下界 x≥{f}）"))
        else:
            edges.append(Edge(ground, i, p.hi, f"档位上限：{labels[i]}≤{p.hi}"))
            edges.append(Edge(i, ground, -p.lo, f"档位下限：{labels[i]}≥{p.lo}"))

    for s in seams:
        if s.a not in index or s.b not in index:
            raise ValueError(f"seam references unknown machine: {s.a}->{s.b}")
        ia, ib = index[s.a], index[s.b]
        tag = f"接缝#{s.id}" if s.id is not None else "接缝"
        edges.append(
            Edge(
                ia,
                ib,
                s.dmax,
                f"{tag} {labels[ia]}→{labels[ib]}：x{_short(s.b)}−x{_short(s.a)}≤{s.dmax}",
            )
        )
        edges.append(
            Edge(
                ib,
                ia,
                -s.dmin,
                f"{tag} {labels[ib]}→{labels[ia]}：x{_short(s.a)}−x{_short(s.b)}≤{-s.dmin}"
                f"（即 x{_short(s.b)}−x{_short(s.a)}≥{s.dmin}）",
            )
        )

    return System(n=n, edges=edges, labels=labels, index=index, ground=ground)


def _short(machine_no: int) -> str:
    return str(machine_no)


def bellman_ford(
    system: System, source: int, extract_cycle: bool = False
) -> tuple[list[Optional[int]], Optional[dict]]:
    """从 source 跑 Bellman-Ford。

    返回 (dist, cycle)；dist[v] 为 None 表示不可达；
    若存在负环，cycle 为 best-effort 的环信息（边下标与描述）。
    """
    n = system.n
    edges = system.edges
    dist: list[Optional[int]] = [None] * n
    pred: list[Optional[tuple[int, int]]] = [None] * n  # (u, edge_index)
    dist[source] = 0

    for _ in range(n - 1):
        changed = False
        for ei, e in enumerate(edges):
            du = dist[e.u]
            if du is None:
                continue
            nd = du + e.w
            dv = dist[e.v]
            if dv is None or nd < dv:
                dist[e.v] = nd
                pred[e.v] = (e.u, ei)
                changed = True
        if not changed:
            break

    violating: Optional[int] = None
    for ei, e in enumerate(edges):
        du = dist[e.u]
        if du is None:
            continue
        dv = dist[e.v]
        if dv is None or du + e.w < dv:
            violating = ei
            break

    if violating is None:
        return dist, None

    cycle_info: Optional[dict] = {"violating_edge": violating, "edges": []}
    if extract_cycle:
        e = edges[violating]
        cur = e.v
        # 沿前驱走 n 次，进入负环
        for _ in range(n):
            p = pred[cur]
            if p is None:
                break
            cur = p[0]
        start = cur
        seen_edges: list[int] = []
        nodes = [start]
        x = start
        for _ in range(n + 2):
            p = pred[x]
            if p is None:
                break
            pu, ei = p
            seen_edges.append(ei)
            nodes.append(pu)
            x = pu
            if x == start:
                break
        cycle_info["edges"] = seen_edges
        cycle_info["nodes"] = nodes
    return dist, cycle_info


def _cycle_descriptions(system: System, cycle_info: Optional[dict]) -> list[dict]:
    if not cycle_info:
        return []
    out: list[dict] = []
    for ei in cycle_info.get("edges", []):
        if 0 <= ei < len(system.edges):
            e = system.edges[ei]
            out.append(
                {
                    "from": system.labels[e.u],
                    "to": system.labels[e.v],
                    "weight": e.w,
                    "constraint": e.desc,
                }
            )
    if not out:
        e = system.edges[cycle_info["violating_edge"]]
        out.append(
            {
                "from": system.labels[e.u],
                "to": system.labels[e.v],
                "weight": e.w,
                "constraint": e.desc,
            }
        )
    return out


def conflict_report(
    projectors: Sequence[Projector] | dict[int, Projector],
    seams: Sequence[Seam],
    fixed: dict[int, int],
) -> Optional[dict]:
    """若系统不可行，返回负环解释；可行返回 None。"""
    system = build_system(projectors, seams, fixed)
    _, cycle = bellman_ford(system, system.ground, extract_cycle=True)
    if cycle is None:
        return None
    chain = _cycle_descriptions(system, cycle)
    total = sum(item["weight"] for item in chain) if chain else None
    return {
        "code": "NEGATIVE_CYCLE",
        "message": "差分约束图存在负权环：这些接缝与已发固定档位无法同时满足",
        "cycle_total_weight": total,
        "cycle": chain,
    }


def feasible(
    projectors: Sequence[Projector] | dict[int, Projector],
    seams: Sequence[Seam],
    fixed: dict[int, int],
) -> bool:
    return conflict_report(projectors, seams, fixed) is None


def machine_interval(
    machine_no: int,
    projectors: Sequence[Projector] | dict[int, Projector],
    seams: Sequence[Seam],
    fixed: dict[int, int],
) -> Optional[IntervalResult]:
    """计算 machine_no 在其余约束下的可行档位整数闭区间 [L, U]。

    调用时 machine_no 不应出现在 fixed 中（发单前的机器）。
    若全场已无解，返回 None。
    """
    if isinstance(projectors, dict):
        plist = list(projectors.values())
    else:
        plist = list(projectors)
    if machine_no not in {p.machine_no for p in plist}:
        raise KeyError(f"unknown machine {machine_no}")
    if machine_no in fixed:
        f = int(fixed[machine_no])
        return IntervalResult(lo=f, hi=f, feasible=True)

    system = build_system(plist, seams, fixed)
    fwd, cycle = bellman_ford(system, system.ground, extract_cycle=True)
    if cycle is not None or fwd[system.ground] is None:
        return IntervalResult(lo=0, hi=0, feasible=False, cycle=_cycle_descriptions(system, cycle))

    rev_edges = [Edge(e.v, e.u, e.w, e.desc) for e in system.edges]
    rev_system = System(system.n, rev_edges, system.labels, system.index, system.ground)
    rev_dist, rev_cycle = bellman_ford(rev_system, system.ground)
    if rev_cycle is not None:
        return IntervalResult(lo=0, hi=0, feasible=False)

    idx = system.index[machine_no]
    upper = fwd[idx]
    dist_to_ground = rev_dist[idx]  # 反向图 Z->m 最短路 == 原图 m->Z 最短路
    lower = -dist_to_ground  # type: ignore[operator]
    if upper is None or dist_to_ground is None:
        return IntervalResult(lo=0, hi=0, feasible=False)
    if lower > upper:
        return IntervalResult(lo=int(lower), hi=int(upper), feasible=False)
    return IntervalResult(lo=int(lower), hi=int(upper), feasible=True)


def nearest_choice(
    machine_no: int,
    current_level: int,
    projectors: Sequence[Projector] | dict[int, Projector],
    seams: Sequence[Seam],
    fixed: dict[int, int],
) -> Optional[Choice]:
    """取「发单时仍能让全场有共同解」且离当前档位最近的整数档。

    可行档为闭区间 [L,U]，clamp 当前档即得到唯一的最近档
    （若当前档落在区间内则就是当前档本身，距离 0）。
    选定后再用完整负环检测复核一次，保证落单后全场可满足。
    """
    interval = machine_interval(machine_no, projectors, seams, fixed)
    if interval is None or not interval.feasible:
        return None

    lo, hi = interval.lo, interval.hi
    gear = max(lo, min(int(current_level), hi))

    # 防御性复核：把候选档固定后必须仍存在全场共同解。
    if not feasible(projectors, seams, {**fixed, machine_no: gear}):
        return None

    return Choice(gear=gear, lo=lo, hi=hi, distance=abs(gear - int(current_level)))


def solve_assignment(
    projectors: Sequence[Projector] | dict[int, Projector],
    seams: Sequence[Seam],
    fixed: dict[int, int],
) -> Optional[dict[int, int]]:
    """求一组完整整数档位解（供更正后重算快照与自测核对）。

    Bellman-Ford 从基准点出发的最短路距离本身就是一组可行解
    （dist[v] - dist[u] <= w 对每条边成立）。
    """
    if isinstance(projectors, dict):
        plist = list(projectors.values())
    else:
        plist = list(projectors)
    system = build_system(plist, seams, fixed)
    dist, cycle = bellman_ford(system, system.ground)
    if cycle is not None:
        return None
    return {p.machine_no: int(dist[system.index[p.machine_no]]) for p in plist}  # type: ignore[arg-type]


def verify_assignment(
    assignment: dict[int, int],
    projectors: Sequence[Projector] | dict[int, Projector],
    seams: Sequence[Seam],
) -> list[str]:
    """核对一组档位是否满足全部范围与接缝，返回违规说明列表（空=通过）。"""
    if isinstance(projectors, dict):
        pmap = projectors
    else:
        pmap = {p.machine_no: p for p in projectors}
    violations: list[str] = []
    for no, level in assignment.items():
        p = pmap.get(no)
        if p is None:
            violations.append(f"未知机号 {no}")
        elif not (p.lo <= level <= p.hi):
            violations.append(f"机号{no} 档位 {level} 超出范围 [{p.lo},{p.hi}]")
    for s in seams:
        if s.a not in assignment or s.b not in assignment:
            violations.append(f"接缝 {s.a}->{s.b} 缺少档位赋值")
            continue
        diff = assignment[s.b] - assignment[s.a]
        if not (s.dmin <= diff <= s.dmax):
            violations.append(
                f"接缝 机号{s.a}→机号{s.b} 差值 {diff} 不在允许闭区间 [{s.dmin},{s.dmax}]"
            )
    return violations
