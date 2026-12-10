"""GCN ADMET benchmark helper module.

Featurizes molecules into SAS graphs (``sasviya.network``) and trains + evaluates
a GINE model on the official TDC ADMET benchmark.
"""

import copy
import logging
import multiprocessing
import numpy as np
import pandas as pd
import sasviya.network as sasnet
import time
import torch
import torch.nn.functional as F  # noqa: N812
from concurrent.futures import ProcessPoolExecutor
from datetime import timedelta
from functools import cache
from pathlib import Path
from sklearn.preprocessing import OneHotEncoder
from torch import nn
from torch_geometric.loader import DataLoader
from torch_geometric.nn import GINEConv, global_max_pool, global_mean_pool

logger = logging.getLogger(__name__)




# ===========================================================================
# SECTION 1 -- TDC benchmark access
# ===========================================================================

class ADMETDataset:
    """Manage a Therapeutics Data Commons (TDC) ADMET benchmark dataset.
 
    Provides a unified interface for loading an ADMET benchmark dataset,
    obtaining training and validation splits, and evaluating predictions
    on the fixed test set.

    ``group`` is the TDC ``admet_group``; ``name`` is TDC's normalized dataset name;
    ``all_df`` is train_val + test (the featurize order) with TDC's native
    ``Drug``/``Drug_ID``/``Y`` columns; ``test_smiles`` is the fixed test-set SMILES
    (``Drug``) order, which is the order TDC scores predictions in.
    """

    def __init__(self, path, dataset="Solubility_AqSolDB"):
        """Download a fresh copy of the TDC ADMET group into ``path`` and load ``dataset``."""
        import shutil
        from tdc.benchmark_group import admet_group
        path = Path(path)
        path.mkdir(parents=True, exist_ok=True)
        # TDC skips the download whenever admet_group/ exists, even if it is incomplete
        shutil.rmtree(path / "admet_group", ignore_errors=True)
        (path / "admet_group.zip").unlink(missing_ok=True)
        self.group = admet_group(path=str(path))   # downloads + extracts
        benchmark = self.group.get(dataset)        # force a read so missing files fail now
        self.name = benchmark["name"]
        self.all_df = pd.concat([benchmark["train_val"], benchmark["test"]], ignore_index=True)
        self.test_smiles = benchmark["test"]["Drug"].tolist()
        logger.info("TDC ADMET group ready | dataset: %s", self.name)

    def train_valid_split(self, seed=1):
        """Return TDC's (train, valid) frames for ``seed``."""
        return self.group.get_train_valid_split(
            benchmark=self.name, split_type="default", seed=seed)

    def evaluate_many(self, preds_per_seed):
        """Score per-seed test predictions with TDC; returns [mean, std] for this dataset."""
        return self.group.evaluate_many(preds_per_seed)[self.name]


# ===========================================================================
# SECTION 2 -- Query graphs + PATTERNMATCH
# ===========================================================================

@cache
def build_queries():
    """Build the pattern graphs behind the ``query_*`` SAS features.

    Returns a list of ``sasnet.Graph`` query objects; its length sets the number of
    ``query_*`` columns in ``get_feature_names()``. Cached so the fixed pattern graphs
    are built once per process.
    """
    queries = [sasnet.Graph(nodes_data=[[0, {"atomic_num": atomic_num}]]) for atomic_num in range(4, 21)]

    for length in (2, 4, 6):
        chain = sasnet.path_graph(length)
        chain.set_node_attributes(6, "atomic_num", inplace=True)
        queries.append(chain)

    for a, b in ((0, 0), (0, 1), (1, 1)):
        bond = sasnet.Graph()
        bond.add_node(0, is_aromatic=a)
        bond.add_node(1, is_aromatic=b)
        bond.add_edge(0, 1)
        queries.append(bond)

    return queries


def query_counts(g, queries):
    """Count the matches of each query graph in ``g``, in ``queries`` order.

    Multi-node queries run PATTERNMATCH through ``sasnet.query``; every mapping is
    counted (symmetry is not broken). A single-node query matches each node whose
    attributes equal the query node's, so it is counted directly without a CAS call.
    A target with no edges cannot match a query that has edges (and PATTERNMATCH needs
    a links table), so those counts are 0.
    """
    nodes = [attrs for _, attrs in g.nodes(data=True)]
    counts = []
    for q in queries:
        if q.number_of_nodes() == 1 and q.number_of_edges() == 0:
            q_attrs = next(iter(q.nodes(data=True)))[1]
            counts.append(sum(all(attrs.get(k) == v for k, v in q_attrs.items()) for attrs in nodes))
        elif q.number_of_edges() > 0 and g.number_of_edges() == 0:
            counts.append(0)
        else:
            counts.append(g.query(q, _generate_output=False).solution_summary.number_of_matches)
    return counts


# ===========================================================================
# SECTION 3 -- Label walks
# ===========================================================================

def _list_label_walks(max_steps):
    """List every label-walk pattern of up to ``max_steps`` steps, shortest first.

    A pattern numbers the labels along a walk 1, 2, ... by first appearance, e.g.
    labels C-O-C-N -> (1, 2, 1, 3). Consecutive repeats such as (1, 1) are included,
    since neighboring nodes can share a label.
    """
    level = [(1,)]
    patterns = list(level)
    for _ in range(max_steps):
        level = [walk + (j,) for walk in level for j in range(1, max(walk) + 2)]
        patterns += level
    return patterns

# longest label walk, in steps
WALK_LENGTH = 3
LABEL_WALK_INDEX = {pattern: i for i, pattern in enumerate(_list_label_walks(WALK_LENGTH))}
NUM_LABEL_WALKS = len(LABEL_WALK_INDEX)


def label_walk_counts(g, node_attr):
    """Count label-walk patterns of up to ``WALK_LENGTH`` steps, summed over all start nodes.

    Similar to anonymous walks, but nodes are numbered by their ``node_attr`` value rather
    than their identity: two walks match when their label sequences repeat in the same
    pattern, regardless of the actual values (C-C-C-N and N-N-N-O both give (1, 1, 1, 2)).
    Returns an array in ``LABEL_WALK_INDEX`` order.
    """
    node_attrs = [data[node_attr] for _, data in g.nodes.data()]
    counts = np.zeros(NUM_LABEL_WALKS)

    def extend(node, pattern, ident):
        counts[LABEL_WALK_INDEX[pattern]] += 1
        if len(pattern) > WALK_LENGTH:
            return
        for neighbor in g.neighbors(node):
            key = node_attrs[neighbor]
            is_new = key not in ident
            if is_new:
                ident[key] = len(ident) + 1
            extend(neighbor, pattern + (ident[key],), ident)
            if is_new:
                del ident[key]

    for node in g.nodes():
        extend(node, (1,), {node_attrs[node]: 1})
    return counts


# ===========================================================================
# SECTION 4 -- Feature names
# ===========================================================================

BASE_FEATURE_NAMES = (
    "diameter", "wt_deg_assort", "unwt_deg_assort", "num_nodes", "num_cycles",
    "assort_aromatic", "assort_atomic_num", "num_CCs", "num_edges_bcc",
    "num_leaf", "num_artpoints", "density", "carbon_diameter", "carbon_cycles",
    "carbon_CCs",
)

COMPOSITION_FEATURE_NAMES = (
    "frac_aromatic_atoms", "frac_sp3", "frac_N", "frac_O",
    "num_charged_atoms", "sum_abs_formal_charge",
)


@cache
def get_feature_names():
    """Return the graph-attribute names used by the model, in packing order.

    Cached because the names are fixed for the process and are requested once per
    molecule during featurization.
    """
    names = list(BASE_FEATURE_NAMES)
    names += ["query_" + str(i) for i in range(len(build_queries()))]
    names += ["walk_" + str(i) for i in range(NUM_LABEL_WALKS)]
    names += COMPOSITION_FEATURE_NAMES
    return names


# ===========================================================================
# SECTION 5 -- Featurization (SAS graph -> fully annotated g)
# ===========================================================================

ONE_HOT_CATEGORIES = {
    "atomic_num": [6, 7, 8, 15, 16],
    "hybridization": ["UNSPECIFIED", "S", "SP", "SP2", "SP3", "SP2D", "SP3D", "SP3D2", "OTHER"],
}

NODE_ATTRS = (
    ["close_unwt", "atomic_num", "atomic_weight", "degree_out_wt",
     "degree_out_unwt", "formal_charge", "is_aromatic"]
    + [attr + "_" + str(c) for attr, cats in ONE_HOT_CATEGORIES.items() for c in cats]
)


# Fixed categories keep the output columns identical for every molecule, and values
# outside them encode as all zeros. The encoders are created once and re-fitted per
# molecule by fit_transform_node_attribute; refitting on fixed categories is stateless.
ONE_HOT_ENCODERS = {
    attr: OneHotEncoder(categories=[cats], handle_unknown="ignore", sparse_output=False, dtype=int)
    for attr, cats in ONE_HOT_CATEGORIES.items()
}


def compute_composition(g):
    """Return the 6 composition values for ``g``, in COMPOSITION_FEATURE_NAMES order."""
    n_total = g.number_of_nodes()
    if n_total == 0:
        return [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]

    n_aromatic = 0
    n_sp3 = 0
    n_nitrogen = 0
    n_oxygen = 0
    n_charged = 0
    sum_abs_charge = 0
    for _, attrs in g.nodes(data=True):
        if attrs.get("is_aromatic"):
            n_aromatic += 1
        if attrs.get("hybridization") == "SP3":
            n_sp3 += 1
        if attrs.get("atomic_num") == 7:
            n_nitrogen += 1
        elif attrs.get("atomic_num") == 8:
            n_oxygen += 1
        charge = attrs.get("formal_charge", 0) or 0
        if charge != 0:
            n_charged += 1
        sum_abs_charge += abs(charge)

    return [
        n_aromatic / n_total, n_sp3 / n_total, n_nitrogen / n_total,
        n_oxygen / n_total, float(n_charged), float(sum_abs_charge),
    ]


def _safe_float(value):
    """Coerce a possibly-missing/NaN/infinite feature value to a finite plain float."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 0.0
    return value if np.isfinite(value) else 0.0


def make_features(smiles, target, queries):
    """Build a fully annotated SAS graph for one molecule.

    Attaches node attributes (see ``NODE_ATTRS``) and whole-graph features (see
    ``get_feature_names()``), and the regression target.

    Args:
        smiles: the molecule's SMILES string.
        target: regression target value.
        queries: query graphs from ``build_queries()``.

    Returns ``(g, None)`` with the annotated ``sasnet.Graph``, or ``(None, error)``. The
    error message is returned rather than raised or printed so failures from pool workers
    (whose stdout does not reach the notebook) are reported by the calling process.
    """
    try:
        g = sasnet.from_molecule(smiles, suppress_warnings=True)
        carbon_nodes = [n for n, attr in g.nodes(data=True) if attr["atomic_symbol"] == "C"]
        g_carbon = sasnet.to_index_graph(sasnet.induced_subgraph(g, carbon_nodes))

        g.centrality_degree(inplace=True)
        g.centrality_closeness(inplace=True)
        g.centrality_degree(edge_weight="bond_order", inplace=True)
        for attr, encoder in ONE_HOT_ENCODERS.items():
            sasnet.fit_transform_node_attribute(g, attr, encoder, inplace=True)

        g.graph["diameter"] = g.diameter()
        g.graph["wt_deg_assort"] = g.assortativity_degree(edge_weight="bond_order")
        g.graph["unwt_deg_assort"] = g.assortativity_degree()
        g.graph["num_nodes"] = g.number_of_nodes()
        g.graph["num_cycles"] = g.cycle_count()
        g.graph["assort_aromatic"] = g.assortativity_nominal("is_aromatic")
        g.graph["assort_atomic_num"] = g.assortativity_numeric("atomic_num")
        g.graph["num_CCs"] = g.connected_component_count()
        g.graph["num_edges_bcc"] = (
            g.get_nlargest_biconcomps(1)[0].number_of_edges() if g.number_of_edges() > 0 else 0)
        g.graph["num_leaf"] = g.leaf_node_count()
        g.graph["num_artpoints"] = g.articulation_point_count()
        g.graph["density"] = g.density()
        g.graph["carbon_diameter"] = g_carbon.diameter() if g_carbon.number_of_edges() > 0 else 0
        g.graph["carbon_cycles"] = g_carbon.cycle_count() if g_carbon.number_of_edges() > 0 else 0
        g.graph["carbon_CCs"] = g_carbon.connected_component_count() if g_carbon.number_of_nodes() > 0 else 0

        for i, count in enumerate(query_counts(g, queries)):
            g.graph["query_" + str(i)] = count

        for i, value in enumerate(label_walk_counts(g, "atomic_num")):
            g.graph["walk_" + str(i)] = value

        for name, value in zip(COMPOSITION_FEATURE_NAMES, compute_composition(g)):
            g.graph[name] = value

        for name in get_feature_names():
            g.graph[name] = _safe_float(g.graph.get(name))

        g.graph["y"] = [float(target)]
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}"
    else:
        return g, None


_worker_queries = None


def _init_featurize_worker(queries):
    """Pool initializer: keep ``queries`` in the worker so they are sent once, not per task.

    Required for the ``forkserver`` start method, whose workers start from a clean
    interpreter and do not inherit this module's globals from the parent process.
    """
    global _worker_queries  # noqa: PLW0603
    _worker_queries = queries


def _featurize_in_worker(smiles, target):
    """Featurize one molecule in a pool worker with the queries set by the initializer."""
    return make_features(smiles, target, _worker_queries)


def _with_progress(iterable, total, verbose):
    """Collect ``iterable`` into a list, printing progress, rate and ETA about every 5%."""
    results = []
    start = time.perf_counter()
    step = max(1, total // 20)
    for item in iterable:
        results.append(item)
        done = len(results)
        if verbose and (done % step == 0 or done == total):
            elapsed = time.perf_counter() - start
            eta = elapsed / done * (total - done)
            print(f"  featurized {done}/{total} ({done / total:.0%})  "
                  f"elapsed {timedelta(seconds=int(elapsed))}  "
                  f"ETA {timedelta(seconds=int(eta))}  ({done / elapsed:.1f} mol/s)", flush=True)
    return results


def featurize_dataset(all_df, queries, target="Y", num_workers=None, verbose=True):
    """Featurize every molecule in ``all_df`` (needs ``Drug``/``Drug_ID``/``target`` columns).

    Graphs are keyed by SMILES (``Drug``), the column TDC splits on, so every
    row maps to its own graph; a ``ValueError`` is raised if any SMILES repeats.

    Runs sequentially, or across ``num_workers`` processes with
    ``concurrent.futures.ProcessPoolExecutor`` when ``num_workers > 1``. Each
    worker receives ``queries`` once, and input order is preserved. Molecules that fail to featurize are reported (row,
    ``Drug_ID``, SMILES, exception, and the failing line of ``make_features``)
    and left out of the result; a ``RuntimeError`` is raised if every molecule fails.
    With ``verbose`` it prints progress with an ETA and the total time taken.

    Returns ``(graphs, failed)``: ``graphs`` maps SMILES -> the annotated
    ``sasnet.Graph``; ``failed`` is a DataFrame of the skipped molecules with columns
    ``row``, ``Drug_ID``, ``Drug`` (SMILES) and ``error`` (empty if none failed).
    """
    t0 = time.perf_counter()
    drug_ids = all_df["Drug_ID"].tolist()
    smiles = all_df["Drug"].tolist()
    targets = all_df[target].tolist()
    repeated = all_df.loc[all_df["Drug"].duplicated(keep=False), "Drug"].unique().tolist()
    if repeated:
        msg = (f"{len(repeated)} SMILES appear in more than one row, so graphs "
               f"cannot be keyed by SMILES; first few: {repeated[:5]}")
        raise ValueError(msg)
    if num_workers and num_workers > 1:
        # sasnet runs native code in-process, so start workers from a clean
        # forkserver rather than forking this (possibly threaded) process
        context = multiprocessing.get_context("forkserver")
        chunksize = max(1, -(-len(smiles) // (num_workers * 4)))
        logger.info("featurizing %d molecules with %d worker processes", len(smiles), num_workers)
        with ProcessPoolExecutor(max_workers=num_workers, mp_context=context,
                                 initializer=_init_featurize_worker,
                                 initargs=(queries,)) as executor:
            results = _with_progress(
                executor.map(_featurize_in_worker, smiles, targets, chunksize=chunksize),
                len(smiles), verbose)
    else:
        results = _with_progress((make_features(s, t, queries) for s, t in zip(smiles, targets)),
                                 len(smiles), verbose)
    if verbose:
        print(f"featurization finished in {timedelta(seconds=int(time.perf_counter() - t0))}", flush=True)

    failed = [(row, did, s, err) for row, (did, s, (_, err))
              in enumerate(zip(drug_ids, smiles, results)) if err]
    if failed:
        logger.warning("featurization failed for %d of %d molecules (skipped):", len(failed), len(smiles))
        for row, did, s, error in failed:
            logger.warning("  [row %d] Drug_ID=%s SMILES=%s error=%s", row, did, s, error)
    if failed and len(failed) == len(smiles):
        msg = "every molecule failed to featurize; see the errors above."
        raise RuntimeError(msg)

    graphs = {s: g for s, (g, _) in zip(smiles, results) if g is not None}
    failed_df = pd.DataFrame(failed, columns=["row", "Drug_ID", "Drug", "error"])
    return graphs, failed_df


# ===========================================================================
# SECTION 6 -- SAS graph g -> torch_geometric Data
# ===========================================================================

def to_pyg_graphs(graphs):
    """Convert ``graphs`` (SMILES -> g) to torch_geometric ``Data`` (SMILES -> Data), once.

    Seeds only move molecules between train and valid, so every split reuses these
    objects instead of reconverting. Nothing downstream modifies them in place.
    """
    feature_names = get_feature_names()
    return {s: sasnet.to_torch_geometric(
        g, node_attrs=NODE_ATTRS, edge_attrs=["bond_order"],
        graph_attrs=feature_names + ["y"], group_node_attrs=NODE_ATTRS,
        group_graph_attrs=feature_names, handle_attr_not_exist="zeros", replace_na=0)
        for s, g in graphs.items()}


def split_dataset(dataset, pyg_graphs, seed=1):
    """Split ``pyg_graphs`` (SMILES -> Data, from ``to_pyg_graphs``) into (train, valid, test) lists.

    Rows are matched by SMILES (``Drug``), the column TDC's scaffold split uses.
    The test set is fixed; only train/valid depend on ``seed``.

    Args:
        dataset: an ``ADMETDataset``.
    """
    train_split, valid_split = dataset.train_valid_split(seed=seed)

    def collect(smiles_list):
        return [pyg_graphs[s] for s in smiles_list if s in pyg_graphs]

    train_data = collect(train_split["Drug"].tolist())
    valid_data = collect(valid_split["Drug"].tolist())
    test_data = collect(dataset.test_smiles)
    return train_data, valid_data, test_data


# ===========================================================================
# SECTION 7 -- GINE model
# ===========================================================================

class GINERegressor(nn.Module):
    """GINE backbone fused with graph-level features at the head.

    The graph goes through ``num_layers`` GINE message-passing layers, is pooled
    (mean + max), and concatenated with the standardized ``graph_attr`` columns
    before a small MLP head predicts one value. ``feature_mean`` / ``feature_std``
    standardize those columns (fit on train).
    """

    def __init__(self, num_node_feat, num_graph_feat, feature_mean, feature_std,
                 hidden=256, num_layers=3, dropout=0.2):
        super().__init__()
        self.dropout = dropout

        self.convs = nn.ModuleList()
        self.bns = nn.ModuleList()
        in_dim = num_node_feat
        for _ in range(num_layers):
            mlp = nn.Sequential(nn.Linear(in_dim, hidden), nn.ReLU(),
                                nn.Linear(hidden, hidden))
            self.convs.append(GINEConv(mlp, train_eps=True, edge_dim=1))
            self.bns.append(nn.BatchNorm1d(hidden))
            in_dim = hidden

        self.register_buffer("feature_mean",
                             torch.as_tensor(feature_mean, dtype=torch.float))
        self.register_buffer("feature_std",
                             torch.as_tensor(feature_std, dtype=torch.float))

        pooled = 2 * hidden                      # mean + max pooling
        self.head = nn.Sequential(
            nn.Linear(pooled + num_graph_feat, hidden), nn.ReLU(), nn.Dropout(dropout),
            nn.Linear(hidden, 1),
        )

    def forward(self, data):
        """Return one prediction per graph in the ``data`` batch."""
        x = data.x.float()
        edge_index = data.edge_index.long()
        edge_weight = data.bond_order.float()

        for conv, bn in zip(self.convs, self.bns):
            x = conv(x, edge_index, edge_weight.unsqueeze(-1))
            x = bn(x)
            x = F.relu(x)
            x = F.dropout(x, p=self.dropout, training=self.training)

        pooled = torch.cat([global_mean_pool(x, data.batch),
                            global_max_pool(x, data.batch)], dim=1)

        ga = data.graph_attr.float()
        ga = (ga - self.feature_mean) / self.feature_std
        pooled = torch.cat([pooled, ga], dim=1)

        return self.head(pooled).view(-1)

    def save_model(self, path, meta):
        """Save this model's weights plus ``meta`` (scalers, hyperparams) to disk."""
        payload = {"state_dict": self.state_dict()}
        for key in meta:
            payload[key] = meta[key]
        torch.save(payload, path)

    @classmethod
    def load_model(cls, path, num_node_feat, map_location="cpu"):
        """Rebuild a GINERegressor from a checkpoint written by ``save_model``.

        Returns (model, checkpoint_dict).
        """
        ckpt = torch.load(path, map_location=map_location)
        model = cls(num_node_feat, len(ckpt["feature_names"]), ckpt["feature_mean"],
                    ckpt["feature_std"], **ckpt["model_kwargs"])
        model.load_state_dict(ckpt["state_dict"])
        return model, ckpt


# ===========================================================================
# SECTION 8 -- Training / evaluation
# ===========================================================================

def target_stats(data_list):
    """Return (mean, std) of the target over a list of Data (fit on train).

    A tiny std is clamped to 1.0 so standardization never divides by ~0.
    """
    values = np.array([float(data.y.item()) for data in data_list], dtype=np.float32)
    std = float(values.std())
    if std <= 1e-6:
        std = 1.0
    return float(values.mean()), std


def feature_stats(data_list):
    """Return (mean, std) tensors for the graph_attr columns, fit on ``data_list``.

    Constant columns get std 1.0 so they are left unscaled.
    """
    matrix = np.stack([data.graph_attr.numpy().ravel() for data in data_list])

    mean = matrix.mean(axis=0)
    std = matrix.std(axis=0)
    std[std < 1e-6] = 1.0
    return torch.tensor(mean, dtype=torch.float), torch.tensor(std, dtype=torch.float)


def evaluate_mae(model, data_list, y_mean, y_std, device="cpu", batch_size=64, trues=None):
    """Return the MAE (in original target units) of ``model`` over ``data_list``.

    ``trues`` are the targets of ``data_list``; pass them when evaluating the same data
    repeatedly (e.g. once per epoch) so only the model is rerun. Read from ``data_list``
    when omitted.
    """
    if trues is None:
        trues = np.array([float(d.y.item()) for d in data_list])
    preds = predict(model, data_list, y_mean, y_std, device=device, batch_size=batch_size)
    return float(np.abs(trues - preds).mean())


def train_model(model, train_data, valid_data, y_mean, y_std, device="cpu",
                epochs=300, batch_size=64, lr=1e-3, weight_decay=1e-5, patience=30):
    """Train ``model`` with early stopping on validation MAE.

    The target is standardized with (y_mean, y_std) and the loss is Huber
    (smooth L1, beta=1.0). Training stops after ``patience`` epochs without
    improvement; the best-validation weights are restored. Returns (model, best_val_mae).
    """
    model = model.to(device)
    train_loader = DataLoader(train_data, batch_size=batch_size, shuffle=True)
    optimizer = torch.optim.Adam(model.parameters(), lr=lr, weight_decay=weight_decay)
    scheduler = torch.optim.lr_scheduler.ReduceLROnPlateau(
        optimizer, mode="min", factor=0.5, patience=10)
    valid_trues = np.array([float(d.y.item()) for d in valid_data])

    best_mae = float("inf")
    best_state = None
    bad_epochs = 0
    for epoch in range(1, epochs + 1):
        model.train()
        for cpu_batch in train_loader:
            batch = cpu_batch.to(device)
            optimizer.zero_grad()
            out = model(batch)
            y = (batch.y.float().view(-1) - y_mean) / y_std
            loss_value = F.smooth_l1_loss(out, y, beta=1.0)
            loss_value.backward()
            optimizer.step()

        val_mae = evaluate_mae(model, valid_data, y_mean, y_std, device=device,
                               batch_size=batch_size, trues=valid_trues)
        scheduler.step(val_mae)
        if val_mae < best_mae - 1e-4:
            best_mae = val_mae
            bad_epochs = 0
            best_state = copy.deepcopy(model.state_dict())
        else:
            bad_epochs += 1
        if epoch % 20 == 0:
            logger.info("    epoch %d  val_MAE=%.4f  best=%.4f", epoch, val_mae, best_mae)
        if bad_epochs >= patience:
            break

    if best_state is not None:
        model.load_state_dict(best_state)
    return model, best_mae


def predict(model, data_list, y_mean, y_std, device="cpu", batch_size=64):
    """Return de-standardized predictions for ``data_list``, in input order.

    Input order is preserved (the TDC test order must stay aligned for scoring).
    ``model`` is moved to ``device`` if it is not already there.
    """
    loader = DataLoader(data_list, batch_size=batch_size)
    model = model.to(device)
    model.eval()
    preds = []
    with torch.no_grad():
        for cpu_batch in loader:
            batch = cpu_batch.to(device)
            preds.append(model(batch).cpu().numpy() * y_std + y_mean)
    return np.concatenate(preds)


# ===========================================================================
# SECTION 9 -- The official multi-seed run
# ===========================================================================


def run_all_seeds(dataset, graphs,
                  seeds=(1, 2, 3, 4, 5), save_root="models", device=None,
                  model_kwargs=None, train_kwargs=None):
    """Train GINE for each seed on the network + comp features and save every model.

    Args:
        dataset: an ``ADMETDataset``; supplies the train/valid splits and TDC scoring.
        seeds: TDC's official train/valid seeds (mean +/- std is reported over these).

    Returns (official, out_dir, seed_times): official = [mean, std] test MAE from the
    TDC scorer; seed_times = per-seed training time in seconds.
    """
    if device is None:
        device = "cuda" if torch.cuda.is_available() else "cpu"

    final_model_kwargs = {} if model_kwargs is None else dict(model_kwargs)
    train_kwargs = train_kwargs or {}

    tag = "GINE_network_comp"
    out_dir = Path(save_root) / tag
    out_dir.mkdir(parents=True, exist_ok=True)
    feature_names = get_feature_names()
    name, test_smiles = dataset.name, dataset.test_smiles

    # a few molecules can fail to featurize (e.g. unparseable SMILES); TDC scoring
    # requires one prediction per official test row, so track which ones to impute
    present_test_smiles = [s for s in test_smiles if s in graphs]
    missing_test_smiles = [s for s in test_smiles if s not in graphs]
    if missing_test_smiles:
        logger.warning("%d test molecule(s) missing from graphs, imputing with train mean: %s",
                       len(missing_test_smiles), missing_test_smiles)

    pyg_graphs = to_pyg_graphs(graphs)
    preds_per_seed = []
    seed_times = []
    for seed in seeds:
        train_data, valid_data, test_data = split_dataset(dataset, pyg_graphs, seed=seed)
        path = out_dir / ("GINE_seed" + str(seed) + ".pt")

        y_mean, y_std = target_stats(train_data)
        f_mean, f_std = feature_stats(train_data)

        torch.manual_seed(seed)
        model = GINERegressor(train_data[0].x.size(1), len(feature_names), f_mean, f_std,
                              **final_model_kwargs)
        started = time.perf_counter()
        model, best_val = train_model(model, train_data, valid_data,
                                      y_mean, y_std, device=device, **train_kwargs)
        elapsed = time.perf_counter() - started
        seed_times.append(elapsed)

        model.save_model(path, {
            "feature_names": feature_names,
            "feature_mean": f_mean,
            "feature_std": f_std,
            "y_mean": y_mean,
            "y_std": y_std,
            "model_kwargs": final_model_kwargs,
            "dataset": name,
            "seed": seed,
            "train_seconds": elapsed,
        })
        raw_preds = predict(model, test_data, y_mean, y_std, device=device)
        if missing_test_smiles:
            pred_by_smiles = dict(zip(present_test_smiles, raw_preds))
            test_preds = np.array([pred_by_smiles.get(s, y_mean) for s in test_smiles])
        else:
            test_preds = raw_preds
        preds_per_seed.append({name: test_preds})
        # log only the file name so local directory layouts are not exposed in outputs
        logger.info("  seed %d %s  val MAE %.4f  trained in %s -> %s",
                    seed, tag, best_val, timedelta(seconds=round(elapsed)), path.name)

    official = dataset.evaluate_many(preds_per_seed)     # [mean, std]
    total = sum(seed_times)
    logger.info("%s: official test MAE %.4f +/- %.4f | training %s total, %s per model",
                tag, official[0], official[1], timedelta(seconds=round(total)),
                timedelta(seconds=round(total / len(seed_times))))
    return official, str(out_dir), seed_times
