/** Use the phone's local clock zone for server-recorded Unix seconds. */
export function messageTime(stamp: number) {
  const date = new Date(stamp * 1000);
  const pad = (value: number) => String(value).padStart(2, '0');
  const clock = [date.getHours(), date.getMinutes(), date.getSeconds()].map(pad).join(':');
  return date.toDateString() === new Date().toDateString() ? clock :
    `${date.getMonth() + 1}/${date.getDate()} ${clock}`;
}
