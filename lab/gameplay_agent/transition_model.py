"""Online conditional frequencies for exploration. No acceptance or bug labels."""

from collections import Counter, defaultdict


class TransitionModel:
    """Predict sampled states from the preceding state and requested controls.

    The conditioning key contains the requested horizon and observation addresses.
    The actual duration, control stream, skips and result are unknown at prediction
    time. A first visit supplies training data, never a novelty bonus.
    """

    def __init__(self):
        self.outcomes = defaultdict(Counter)
        self.forecasts = {}

    def observe(self, event, transitions):
        """Score against earlier replays only, then learn the new trajectory."""
        rows = []
        previous = 0.0
        for edge in transitions:
            key = edge["source"], edge["request"]
            observed = edge["target"]
            prior = self.outcomes[key]
            count = prior.total()
            row = dict(source=key[0], request=key[1], observed=observed,
                       samples=edge["samples"], prior_count=count, excess=0.0)
            if count:
                predicted, frequency = prior.most_common(1)[0]
                probability = prior[observed] / count
                deviation = 1.0 - probability
                # Only the onset of a disagreement earns credit. Discount small
                # samples and never sum bonuses just because a route is longer.
                excess = max(0.0, deviation - previous) * count / (count + 1)
                row.update(predicted=predicted, predicted_probability=frequency / count,
                           observed_probability=probability, excess=excess)
                previous = deviation
            rows.append(row)
        for row in rows:
            self.outcomes[row["source"], row["request"]][row["observed"]] += 1
        self.forecasts[event] = rows

    def priorities(self):
        return {event: max((row["excess"] for row in rows), default=0.0)
                for event, rows in self.forecasts.items()}

    def export(self):
        return [{"observation_id": event, "forecasts": rows}
                for event, rows in self.forecasts.items()]
