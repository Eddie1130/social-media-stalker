const fields = ['posts', 'mediaPosts', 'likes', 'followers', 'following'];
const extraFields = ['listed', 'hearts'];
const sources = ['profile_query', 'fxtwitter_timeline', 'twscrape_profile'];

export const isOfficialCount = value => Number.isSafeInteger(value) && value >= 0;

export function mergeOfficialCounts(previous, observation) {
  if (!isOfficialCount(observation?.observedAt) || !sources.includes(observation?.source)) return previous;
  const validFields = fields.filter(key => isOfficialCount(observation[key]));
  const validExtra = extraFields.filter(key => isOfficialCount(observation.extra?.[key]));
  if (!validFields.length && !validExtra.length) return previous;

  const result = { ...previous, extra: { ...previous?.extra }, fieldObservedAt: { ...previous?.fieldObservedAt } };
  let changed = false;
  const collect = (key, destination, values, timestampKey = key) => {
    const prior = result.fieldObservedAt[timestampKey] ?? (isOfficialCount(destination[key]) ? previous?.observedAt : undefined);
    const explicitTime = observation.fieldObservedAt?.[timestampKey];
    const at = isOfficialCount(explicitTime) && explicitTime <= observation.observedAt ? explicitTime : observation.observedAt;
    if (isOfficialCount(prior) && at < prior) return;
    result.fieldObservedAt[timestampKey] = at;
    destination[key] = values[key];
    if (key === 'followers') {
      if (typeof observation.extra?.approximateFollowers === 'boolean') result.extra.approximateFollowers = observation.extra.approximateFollowers;
      else delete result.extra.approximateFollowers;
    }
    changed = true;
  };
  for (const key of validFields) collect(key, result, observation);
  for (const key of validExtra) collect(key, result.extra, observation.extra, `extra.${key}`);
  if (!changed) return previous;
  if (!isOfficialCount(previous?.observedAt) || observation.observedAt >= previous.observedAt) {
    result.observedAt = observation.observedAt;
    result.source = observation.source;
  }
  if (!Object.keys(result.extra).length) delete result.extra;
  return result;
}
