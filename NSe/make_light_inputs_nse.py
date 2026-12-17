#!/usr/bin/env python3
"""Put the two light inputs on the NSe model grid, gap-free.

* Kd490 (physics, radiation kc2): CMEMS 1/24 deg monthly climatology.
  1. fill each source cell's missing months from its own other months
     (cyclic linear interpolation in time -- December from Nov/Jan);
  2. average the source cells falling into each model cell;
  3. model cells still without data take the nearest model cell with data
     (land included, so the file has no NaN anywhere).
* ADY (ERSEM gelbstoff_absorption_satellite): PML AMM7 46 x 8-day climatology,
  0 on AMM7 land -- which includes the Kattegat/Belts/western Baltic.
  1. bilinear interpolation onto the model grid ignoring AMM7 land (0);
  2. model cells without AMM7 water nearby take the nearest model cell's
     value (land included).

Each output keeps its source's own time axis and variable name and adds a
<var>_source flag: 0 observed, 1 filled in time (Kd only), 2 filled in space
(wet), 3 filled in space (land).

Usage: make_light_inputs_nse.py --bathymetry bathymetry_nse.nc
           --kd KD490_clim.nc --kd-out KD490_clim_nse.nc
           --ady ADY_gle.nc --ady-out ADY_gle_nse.nc [--plots DIR]
"""
import argparse
import datetime
from pathlib import Path

import numpy as np
import xarray as xr
from scipy import ndimage

FLAG_DOC = "0: observed, 1: filled in time from other months, 2: filled from nearest model cell (wet), 3: filled from nearest model cell (land)"


def edges(c):
    c = np.asarray(c, dtype=float)
    mid = 0.5 * (c[1:] + c[:-1])
    return np.concatenate([[c[0] - (mid[0] - c[0])], mid, [c[-1] + (c[-1] - mid[-1])]])


def fill_time_cyclic(a):
    """a: (nt, ...) with NaN. Fill each cell's NaN months by linear
    interpolation between its nearest valid months, cyclically. Cells with
    no valid month stay NaN."""
    nt = a.shape[0]
    flat = a.reshape(nt, -1)
    out = flat.copy()
    valid = np.isfinite(flat)
    cols = np.where(valid.any(axis=0) & ~valid.all(axis=0))[0]
    t = np.arange(nt)
    for c in cols:
        v = valid[:, c]
        tv = t[v]
        yv = flat[v, c]
        # three cycles so every gap has neighbours on both sides
        tt = np.concatenate([tv - nt, tv, tv + nt])
        yy = np.concatenate([yv, yv, yv])
        out[~v, c] = np.interp(t[~v], tt, yy)
    return out.reshape(a.shape)


def nearest_fill(field2d, have):
    """Copy values from the nearest cell where `have` is True."""
    if have.all() or not have.any():
        return field2d
    jj, ii = ndimage.distance_transform_edt(~have, return_distances=False, return_indices=True)
    return field2d[jj, ii]


def to_model_kd(kd_path, lon_m, lat_m, wet):
    src = xr.open_dataset(kd_path)
    raw = src["KD490"].values.astype(float)  # (12, nlat, nlon), NaN = no data
    lon_s, lat_s = src["longitude"].values, src["latitude"].values
    # only the source cells near the model domain
    ilon = np.where((lon_s > lon_m.min() - 0.2) & (lon_s < lon_m.max() + 0.2))[0]
    ilat = np.where((lat_s > lat_m.min() - 0.2) & (lat_s < lat_m.max() + 0.2))[0]
    raw = raw[:, ilat][:, :, ilon]
    lon_s, lat_s = lon_s[ilon], lat_s[ilat]

    observed_src = np.isfinite(raw)
    filled_t = fill_time_cyclic(raw)

    # bin source cells into model cells (source is ~2x finer)
    ex, ey = edges(lon_m), edges(lat_m)
    bx = np.digitize(lon_s, ex) - 1
    by = np.digitize(lat_s, ey) - 1
    okx = (bx >= 0) & (bx < lon_m.size)
    oky = (by >= 0) & (by < lat_m.size)
    ny, nx = lat_m.size, lon_m.size
    nt = raw.shape[0]
    tot = np.zeros((nt, ny, nx))
    cnt = np.zeros((nt, ny, nx))
    obs_cnt = np.zeros((nt, ny, nx))
    BY, BX = np.meshgrid(by, bx, indexing="ij")
    sel = oky[:, None] & okx[None, :]
    BYs, BXs = BY[sel], BX[sel]
    for k in range(nt):
        v = filled_t[k][sel]
        f = np.isfinite(v)
        np.add.at(tot[k], (BYs[f], BXs[f]), v[f])
        np.add.at(cnt[k], (BYs[f], BXs[f]), 1)
        np.add.at(obs_cnt[k], (BYs, BXs), observed_src[k][sel].astype(float))
    with np.errstate(invalid="ignore"):
        kd = tot / cnt
    flag = np.where(obs_cnt > 0, 0, 1).astype(np.int8)
    for k in range(nt):
        have = np.isfinite(kd[k])
        filled = nearest_fill(kd[k], have)
        flag[k][~have & wet] = 2
        flag[k][~have & ~wet] = 3
        flag[k][have & ~wet & (obs_cnt[k] == 0)] = 3
        kd[k] = filled
    return src, kd, flag


def to_model_ady(ady_path, lon_m, lat_m, wet):
    src = xr.open_dataset(ady_path)
    a = src["gelbstoff_absorption_satellite"]
    water = (a > 0).astype(float)
    val = a.where(a > 0, 0.0)
    pts = dict(longitude=xr.DataArray(lon_m, dims="lon"), latitude=xr.DataArray(lat_m, dims="lat"))
    num = val.interp(**pts).transpose("time", "lat", "lon").values
    den = water.interp(**pts).transpose("time", "lat", "lon").values
    with np.errstate(invalid="ignore", divide="ignore"):
        ady = np.where(den > 1e-6, num / den, np.nan)
    flag = np.zeros(ady.shape, dtype=np.int8)
    for k in range(ady.shape[0]):
        have = np.isfinite(ady[k])
        flag[k][~have & wet] = 2
        flag[k][~have & ~wet] = 3
        ady[k] = nearest_fill(ady[k], have)
    return src, a, ady, flag


def write(path, name, data, flag, src_da, src_ds, lon_m, lat_m, history):
    ds = xr.Dataset(
        {
            name: (("time", "lat", "lon"), data.astype(np.float32), {
                k: v for k, v in src_da.attrs.items() if k not in ("_FillValue", "valid_min", "valid_max")
            }),
            name + "_source": (("time", "lat", "lon"), flag, {"long_name": f"origin of {name}", "flag_meanings": FLAG_DOC}),
        },
        coords={"time": src_ds["time"].values, "lat": ("lat", lat_m, {"units": "degrees_north"}),
                "lon": ("lon", lon_m, {"units": "degrees_east"})},
        attrs={"title": f"{name} on the NSe model grid, gap-free", "history": history},
    )
    enc = {name: {"zlib": True, "complevel": 4, "_FillValue": None},
           name + "_source": {"zlib": True, "complevel": 4}}
    ds.to_netcdf(path, encoding=enc)
    assert np.isfinite(data).all()


def report(label, data, flag, wet):
    nt = data.shape[0]
    for k in range(nt):
        f = flag[k][wet]
        print(f"{label} t={k:2d}  wet: observed {np.sum(f == 0):5d}  time-filled {np.sum(f == 1):5d}  "
              f"space-filled {np.sum(f == 2):5d}   min {data[k][wet].min():.4f} max {data[k][wet].max():.4f}")


def plots(outdir, lon_m, lat_m, wet, kd_src, kd_new, kd_flag, ady_src_da, ady_new, ady_flag):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import LogNorm, ListedColormap

    outdir.mkdir(parents=True, exist_ok=True)
    land = np.where(wet, np.nan, 1.0)
    flag_cmap = ListedColormap(["#1f77b4", "#ffbf00", "#d62728", "#cccccc"])
    pts = dict(longitude=xr.DataArray(lon_m, dims="lon"), latitude=xr.DataArray(lat_m, dims="lat"))

    def panel(ax, data, title, norm=None, cmap="viridis", vmin=None, vmax=None, cbar=True):
        im = ax.pcolormesh(lon_m, lat_m, data, norm=norm, cmap=cmap, vmin=vmin, vmax=vmax, shading="auto")
        ax.pcolormesh(lon_m, lat_m, land, cmap=ListedColormap(["#e8e4d8"]), shading="auto")
        ax.set_title(title, fontsize=9)
        ax.set_aspect(1 / np.cos(np.deg2rad(55)))
        ax.tick_params(labelsize=7)
        if cbar:
            plt.colorbar(im, ax=ax, shrink=0.8)
        return im

    # Kd: what the model reads today (KD490_filled interpolated) vs new
    old_all = kd_src["KD490_filled"].interp(**pts).transpose("time", "lat", "lon").values
    raw_all = kd_src["KD490"].interp(**pts).transpose("time", "lat", "lon").values
    # one colour scale for Kd490 and ADY (both m-1), every month/date
    norm = LogNorm(0.02, 1.0)
    scale_label = "[m-1], log -- same scale as Kd490/ADY plots"
    for k in range(12):
        mon = datetime.date(2010, k + 1, 1).strftime("%b")
        fig, axs = plt.subplots(1, 4, figsize=(20, 5), layout="constrained")
        panel(axs[0], np.where(wet, raw_all[k], np.nan), f"Kd490 raw satellite {mon} (white: no data)", norm=norm, cbar=False)
        panel(axs[1], np.where(wet, old_all[k], np.nan), f"Kd490 used now (gaps = 0.03) {mon}", norm=norm, cbar=False)
        im = panel(axs[2], np.where(wet, kd_new[k], np.nan), f"Kd490 new {mon}", norm=norm, cbar=False)
        fig.colorbar(im, ax=axs[:3], shrink=0.8, label="Kd490 " + scale_label)
        panel(axs[3], np.where(wet, kd_flag[k], np.nan), "new: source (blue obs, amber time-fill, red space-fill)",
              cmap=flag_cmap, vmin=-0.5, vmax=3.5, cbar=False)
        fig.suptitle(f"Kd490 [m-1], NSe model grid, {mon}")
        fig.savefig(outdir / f"kd490_{k + 1:02d}_{mon}.png", dpi=110)
        plt.close(fig)

    # ADY: today (bilinear incl. AMM7 land zeros) vs new, every 4th 8-day step
    old = ady_src_da.interp(**pts).transpose("time", "lat", "lon").values
    times = ady_src_da["time"].values
    vmax = 0.4  # for the difference panel
    zero_red = plt.get_cmap("viridis").copy()
    zero_red.set_bad("red")  # ADY = 0 (AMM7 land) has no place on a log scale
    for k in range(0, len(times), 4):
        day = str(times[k])[5:10]
        fig, axs = plt.subplots(1, 4, figsize=(20, 5), layout="constrained")
        panel(axs[0], np.where(wet, old[k], np.nan), f"ADY used now {day} (red: 0)", norm=norm, cmap=zero_red, cbar=False)
        im = panel(axs[1], np.where(wet, ady_new[k], np.nan), f"ADY new {day}", norm=norm, cmap=zero_red, cbar=False)
        fig.colorbar(im, ax=axs[:2], shrink=0.8, label="ADY " + scale_label)
        panel(axs[2], np.where(wet, ady_new[k] - old[k], np.nan), "new - now [m-1]", cmap="RdBu_r", vmin=-vmax / 2, vmax=vmax / 2)
        panel(axs[3], np.where(wet, ady_flag[k], np.nan), "new: source (blue AMM7, red space-fill)",
              cmap=flag_cmap, vmin=-0.5, vmax=3.5, cbar=False)
        fig.suptitle(f"ADY gelbstoff absorption [m-1], NSe model grid, {day}")
        fig.savefig(outdir / f"ady_{k:02d}_{day}.png", dpi=110)
        plt.close(fig)

    # wet-domain statistics through the year
    fig, axs = plt.subplots(1, 2, figsize=(14, 4.5))
    m = np.arange(1, 13)
    axs[0].plot(m, [np.nanmedian(old_all[k][wet]) for k in range(12)], "o-", label="used now, median")
    axs[0].plot(m, [np.median(kd_new[k][wet]) for k in range(12)], "s-", label="new, median")
    axs[0].plot(m, [np.mean(np.isclose(old_all[k][wet], 0.03, atol=1e-4)) for k in range(12)], "k:",
                label="used now: fraction of wet cells at 0.03")
    axs[0].set_xlabel("month"); axs[0].set_title("Kd490 over wet cells [m-1]"); axs[0].legend(fontsize=8)
    d = np.arange(len(times))
    axs[1].plot(d, [np.nanmedian(old[k][wet]) for k in d], "o-", ms=3, label="used now, median")
    axs[1].plot(d, [np.median(ady_new[k][wet]) for k in d], "s-", ms=3, label="new, median")
    axs[1].plot(d, [np.mean(old[k][wet] == 0) for k in d], "k:", label="used now: fraction of wet cells at 0")
    axs[1].set_xlabel("8-day step"); axs[1].set_title("ADY over wet cells [m-1]"); axs[1].legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(outdir / "summary_wet_cells.png", dpi=110)
    plt.close(fig)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--bathymetry", required=True)
    p.add_argument("--kd", required=True)
    p.add_argument("--kd-out", required=True)
    p.add_argument("--ady", required=True)
    p.add_argument("--ady-out", required=True)
    p.add_argument("--plots")
    args = p.parse_args()

    bathy = xr.open_dataset(args.bathymetry)
    lon_m, lat_m = bathy["lon"].values, bathy["lat"].values
    wet = bathy["ocean_mask"].values != 0
    hist = f"{datetime.datetime.now():%Y-%m-%d %H:%M} make_light_inputs_nse.py from %s on the grid of {args.bathymetry}"

    kd_src, kd, kd_flag = to_model_kd(args.kd, lon_m, lat_m, wet)
    report("Kd490", kd, kd_flag, wet)
    write(args.kd_out, "KD490", kd, kd_flag, kd_src["KD490"], kd_src, lon_m, lat_m, hist % args.kd)

    ady_src, ady_da, ady, ady_flag = to_model_ady(args.ady, lon_m, lat_m, wet)
    report("ADY", ady, ady_flag, wet)
    write(args.ady_out, "gelbstoff_absorption_satellite", ady, ady_flag, ady_da, ady_src, lon_m, lat_m, hist % args.ady)

    if args.plots:
        plots(Path(args.plots), lon_m, lat_m, wet, kd_src, kd, kd_flag, ady_da, ady, ady_flag)


if __name__ == "__main__":
    main()
