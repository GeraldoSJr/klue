"""
Collector class is responsible for collecting metrics from a Prometheus server over a specified duration.
It reads metric names from a file, queries Prometheus for the metrics, and writes the results to CSV files.
The CSV files are then compressed into a zip archive for easier handling.

A collection can also run periodically while the emulation is still going on, which is what makes
long emulations possible: the Prometheus of kube-prometheus keeps only 24h of data on an emptyDir,
so anything older than that is deleted before an emulation of several days reaches its end.
"""

import csv
import time
import json
import os
import subprocess
import threading
import zipfile
import glob
from datetime import datetime, timedelta
import requests

class Collector:
    """
    This class collect and process metrics from a Prometheus server.

    Attributes:
        prometheus_host (str): The base URL of the Prometheus server.
        step (int): The step interval (in seconds) for querying metrics.
        metrics_file (str): The file containing the list of metrics to collect.
        interval (int): Seconds between two periodic collections.
        overlap (int): Seconds each periodic collection goes back before the end of the previous one.
    """

    # Prometheus refuses a query_range that resolves to more than 11000 points per time series
    # ("exceeded maximum resolution of 11,000 points per timeseries"), and this limit is not
    # configurable. A window larger than this is split into several requests.
    MAX_POINTS_PER_QUERY = 10000

    # Script that publishes the Prometheus of the cluster on prometheus_host. A collection that runs
    # for days outlives the port-forward it was started with, so it is restarted on connection errors.
    PORT_FORWARD_SCRIPT = "src/port-forward.sh"

    def __init__(self, step, metrics_file='src/metrics.txt', prometheus_host="http://localhost:30222", interval=43200, overlap=300):
        """
        Initializes the collector with the specified step interval, metrics file,
        and Prometheus host URL.
        """
        self.prometheus_host = prometheus_host
        self.step = int(step)
        self.metrics_file = metrics_file
        self.interval = int(interval)
        self.overlap = int(overlap)

        self.stop_event = threading.Event()
        self.periodic_thread = None
        # End of the last collected window. The next one starts `overlap` seconds before it.
        self.last_collected_end = None

    def log(self, message):
        """
        Logs a message with a "[COLLECTOR]" prefix.
        """
        print(f"[COLLECTOR] {message}")

    def read_metrics(self):
        """
        Reads metrics from a specified file and returns them as a list of strings.

        The method opens the file specified by `self.metrics_file` in read mode,
        reads each line, strips any leading or trailing whitespace, and stores
        the cleaned lines in a list. Empty lines and comments are ignored.
        """
        with open(self.metrics_file, 'r') as f:
            metrics = [line.strip() for line in f]
        return [metric for metric in metrics if metric and not metric.startswith("#")]

    def restart_port_forward(self):
        """
        Restarts the port-forward that publishes Prometheus on `prometheus_host`.

        Called when a request fails to reach Prometheus, since a `kubectl port-forward` does not
        survive a restart of the Prometheus pod, and an emulation of several days is very likely
        to outlive the one that was started with it.
        """
        self.log("[INFO] Prometheus is unreachable. Restarting the port-forward.")
        try:
            subprocess.run(["bash", self.PORT_FORWARD_SCRIPT], check=True, timeout=300)
        except (subprocess.SubprocessError, OSError) as e:
            self.log(f"[ERROR] Could not restart the port-forward: {e}")

    def query_windows(self, start_time, end_time):
        """
        Splits the window between `start_time` and `end_time` into windows that Prometheus accepts.

        Each window covers at most MAX_POINTS_PER_QUERY steps. Returns a list of (start, end) pairs
        covering the whole interval.
        """
        span = self.MAX_POINTS_PER_QUERY * self.step

        windows = []
        window_start = start_time
        while window_start < end_time:
            window_end = min(window_start + span, end_time)
            windows.append((window_start, window_end))
            window_start = window_end

        return windows

    def request_metrics(self, metric, start_time, end_time):
        """
        Fetches a metric from a Prometheus server within the given time range.
        """
        if not self.step or self.step <= 0:
            self.log(f"[ERROR] Invalid step value: {self.step}. It must be a positive integer.")
            return None

        try:
            step_duration = f"{self.step}s"
            response = requests.get(
                f"{self.prometheus_host}/api/v1/query_range",
                params={
                    "query": metric,
                    "start": int(start_time),
                    "end": int(end_time),
                    "step": step_duration
                }
            )

            if response.status_code != 200:
                self.log(f"[ERROR] Failed to fetch metric {metric}: {response.text}")
                return None

            return response
        except requests.RequestException as e:
            self.log(f"[ERROR] Request exception for metric {metric}: {e}")
            self.restart_port_forward()
            return None

    def write_csv(self, output_dir, start_time, end_time):
        """
        Writes metrics data to CSV files in the specified output directory.

        This method iterates over a list of metrics, retrieves their data using
        the `request_metrics` method, and writes the results to individual CSV
        files. Each file is named after the metric's name and contains rows of
        timestamped values along with their associated labels.

        A metric whose window is larger than what Prometheus answers in a single request is
        collected in several requests, all of them appended to the same CSV file.
        """
        self.log(f"[INFO] Writing CSV files to {output_dir}")
        windows = self.query_windows(start_time, end_time)

        for metric in self.metrics:
            writer = None
            labelnames = None
            csv_file = None

            for window_start, window_end in windows:
                response = self.request_metrics(metric, window_start, window_end)

                if response is None:
                    continue

                try:
                    results = response.json().get("data", {}).get("result", [])
                except json.JSONDecodeError:
                    self.log(f"[ERROR] Failed to decode JSON for metric {metric}")
                    continue

                if len(results) == 0:
                    continue

                # The file is only created once the first window with data is known, since the
                # columns of the CSV are the labels of the series that come back.
                if writer is None:
                    metric_name = results[0]["metric"].get("__name__", "") or metric
                    labelnames = list(results[0]["metric"].keys())
                    csv_file = open(f"{output_dir}/{metric_name}.csv", "w", encoding="utf-8")
                    writer = csv.writer(csv_file)
                    writer.writerow(["name", "timestamp", "value"] + labelnames)

                for result in results:
                    for values in result["values"]:
                        timestamp = values[0]
                        value = values[1]
                        row = [result["metric"].get("__name__", ""), timestamp, value]
                        for label in labelnames:
                            x = result["metric"].get(label, "")
                            row.append(x)
                        writer.writerow(row)

            if csv_file is None:
                self.log(f"[INFO] No results for metric {metric}")
            else:
                csv_file.close()

    def check_metrics_available(self):
        """
        Checks which of the metrics of `metrics_file` are being scraped by Prometheus.

        Runs before the emulation so that a missing exporter (a Karpenter or a Cluster Autoscaler
        that is not being scraped, for instance) shows up in the first minutes instead of at the end
        of an emulation of several days. Metrics of the provisioner that is not in use are expected
        to be missing, so this only logs what it finds.
        """
        self.metrics = self.read_metrics()
        missing = []

        for metric in self.metrics:
            try:
                response = requests.get(
                    f"{self.prometheus_host}/api/v1/query",
                    params={"query": metric}
                )
                results = response.json().get("data", {}).get("result", [])
            except (requests.RequestException, json.JSONDecodeError) as e:
                self.log(f"[ERROR] Could not check metric {metric}: {e}")
                continue

            if not results:
                missing.append(metric)

        if missing:
            self.log(f"[WARN] {len(missing)} of {len(self.metrics)} metrics have no data in Prometheus right now:")
            for metric in missing:
                self.log(f"[WARN]   {metric}")
            self.log("[WARN] Metrics of the provisioner that is not in use are expected here. Any other one will be missing from the output of this emulation.")
        else:
            self.log(f"[INFO] All {len(self.metrics)} metrics of {self.metrics_file} are being scraped.")

        return missing

    def start_periodic_collection(self):
        """
        Starts collecting the metrics of the emulation every `interval` seconds, in background.

        Each collection covers from `overlap` seconds before the end of the previous one up to the
        moment it runs, so that a sample scraped between two collections is never lost. The first
        window starts when this method is called.
        """
        self.last_collected_end = time.time()
        self.stop_event.clear()

        self.periodic_thread = threading.Thread(
            target=self.periodic_collection,
            name="PeriodicCollectionThread",
            daemon=True
        )
        self.periodic_thread.start()

        self.log(f"[INFO] Collecting metrics every {self.interval}s, with {self.overlap}s of overlap between collections.")

    def periodic_collection(self):
        """
        Collects the metrics of the emulation until `stop_event` is set.

        A collection that fails must not stop the ones that come after it: the window it did not
        collect is kept, so the next collection covers it as well, as long as it still is inside
        the retention of Prometheus.
        """
        while not self.stop_event.wait(self.interval):
            try:
                self.collect_pending_window()
            except Exception as e:
                self.log(f"[ERROR] Collection failed, it will be retried in the next window: {e}")

    def collect_pending_window(self):
        """
        Collects everything scraped since the last collection, plus `overlap` seconds before it.
        """
        end = time.time()
        start = self.last_collected_end - self.overlap
        duration = end - start

        if duration <= 0:
            return

        self.collect(duration=duration)
        self.last_collected_end = end

    def stop_periodic_collection(self):
        """
        Stops the periodic collection and collects the metrics of the last window.
        """
        if self.periodic_thread is None:
            return

        self.stop_event.set()
        self.periodic_thread.join()
        self.periodic_thread = None

        self.log("[INFO] Collecting the last window of the emulation.")
        self.collect_pending_window()

    def collect(self, duration):
        """
        Collects metrics for a specified duration, writes them to CSV files,
        and compresses the files into a ZIP archive.

        Steps:
            1. Logs the start of the metric collection process.
            2. Reads the metrics and stores them.
            3. Creates a timestamped output directory for the CSV files.
            4. Writes the collected metrics to CSV files in the output directory.
            5. Compresses the CSV files into a ZIP archive.
            6. Logs the completion of the zipping process.
        """
        self.log(f"[INFO] Collecting metrics of this emulation for {int(duration)} seconds.")
        self.duration = timedelta(seconds=int(duration))
        self.metrics = self.read_metrics()

        # The whole collection uses a single end, so that every metric covers the same window.
        end_time = int(time.time())
        start_time = end_time - int(self.duration.total_seconds())

        now = datetime.now().strftime("%Y-%m-%d-%H:%M:%S")

        output_dir = f"output_csv_{now}"
        os.makedirs(output_dir, exist_ok=True)
        self.write_csv(output_dir, start_time, end_time)

        # Zip the CSV files
        with zipfile.ZipFile(f"{output_dir}.zip", "w", zipfile.ZIP_DEFLATED) as zip:
            for file in glob.glob(f"{output_dir}/*.csv"):
                zip.write(file)

        self.log(f"[INFO] CSV files zipped to {output_dir}.zip")
