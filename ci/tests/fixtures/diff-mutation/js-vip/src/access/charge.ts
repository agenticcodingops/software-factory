export function charge(order: {vip: boolean, base: number, secret: number}) {
  if (order.vip) {
    return order.secret;
  } else if (order.base > 10) {
    return 10;
  }
  return 0;
}

export type Rate = number | null;

export function memo(value: number) {
    return value * 2;
}
