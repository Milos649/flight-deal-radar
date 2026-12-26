import matplotlib
matplotlib.use("Agg")

import pandas as pd
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from database import BASE_DIR, get_db

def generate_price_chart(flight_data: dict) -> str:
    """
    Összefésüli a SerpApi 60 napos ártörténetét és a lokális SQLite méréseket,
    majd kirajzolja a teljes árgörbét.
    """
    origin = flight_data["origin"]
    destination = flight_data["destination"]
    dep_date = flight_data["departure_date"]
    ret_date = flight_data.get("return_date") or ""

    insights = flight_data.get("price_insights", {})
    google_raw = insights.get("price_history", [])
    records = []

    for point in google_raw:
        if len(point) >= 2:
            dt = pd.to_datetime(point[0], unit="s")
            records.append({"dt": dt, "price_huf": point[1]})

    query = """
        SELECT scraped_at, price_huf
        FROM price_history
        WHERE origin = ? AND destination = ? AND departure_date = ? AND return_date = ?
        ORDER BY scraped_at ASC
    """
    with get_db() as conn:
        local_df = pd.read_sql_query(query, conn, params=(origin, destination, dep_date, ret_date))

    for _, row in local_df.iterrows():
        records.append({"dt": pd.to_datetime(row["scraped_at"]), "price_huf": row["price_huf"]})

    if not records:
        records.append({"dt": pd.Timestamp.now("UTC").tz_localize(None), "price_huf": int(flight_data["price"])})

    df = pd.DataFrame(records).sort_values("dt").drop_duplicates(subset=["dt"])

    current_price = int(flight_data["price"])
    now_naive_utc = pd.Timestamp.now("UTC").tz_localize(None)
    last_dt = max(df["dt"].iloc[-1], now_naive_utc)
    if int(df["price_huf"].iloc[-1]) != current_price:
        df = pd.concat(
            [df, pd.DataFrame([{"dt": last_dt, "price_huf": current_price}])],
            ignore_index=True,
        )
    else:
        last_dt = df["dt"].iloc[-1]

    try:
        plt.figure(figsize=(9, 4.5))
        plt.plot(df["dt"], df["price_huf"], marker="o", markersize=4, linestyle="-", color="#1f77b4", linewidth=2, label="Ártörténet")

        median_price = flight_data.get("median_price")
        if median_price:
            formatted_med = f"{int(median_price):,}".replace(",", " ")
            plt.axhline(
                y=int(median_price),
                color="#ff7f0e",
                linestyle="--",
                linewidth=1.3,
                alpha=0.85,
                label=f"Medián ({formatted_med} Ft)",
            )

        target_price = flight_data.get("target_price_huf")
        if target_price:
            formatted_tgt = f"{int(target_price):,}".replace(",", " ")
            plt.axhline(
                y=int(target_price),
                color="#2ca02c",
                linestyle=":",
                linewidth=1.6,
                alpha=0.9,
                label=f"Célár ({formatted_tgt} Ft)",
            )

        formatted_last = f"{current_price:,}".replace(",", " ")

        plt.scatter(last_dt, current_price, color="#d62728", s=110, zorder=5, label="Jelenlegi ár")
        plt.annotate(
            f" {formatted_last} Ft",
            (last_dt, current_price),
            textcoords="offset points",
            xytext=(5, 5),
            color="#d62728",
            fontsize=11,
            fontweight="bold"
        )

        date_title = f"{dep_date} -> {ret_date}" if ret_date else dep_date
        plt.title(f"60 Napos Ártrend: {origin} -> {destination} ({date_title})", fontsize=13, pad=12, fontweight="bold")
        plt.xlabel("Dátum", fontsize=10)
        plt.ylabel("Ár (HUF)", fontsize=10)
        plt.grid(True, linestyle="--", alpha=0.5)
        plt.legend(loc="upper right", fontsize=9)

        plt.gca().xaxis.set_major_formatter(mdates.DateFormatter("%m.%d"))
        plt.xticks(rotation=25)
        plt.tight_layout()

        date_suffix = f"_{dep_date}" + (f"_{ret_date}" if ret_date else "")
        img_path = BASE_DIR / "data" / f"chart_{origin}_{destination}{date_suffix}.png"
        img_path.parent.mkdir(parents=True, exist_ok=True)
        plt.savefig(img_path, dpi=150)
    finally:
        plt.close()

    return str(img_path)