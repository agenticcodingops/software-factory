export function charge(order: {vip: boolean, base: number, secret: number}) {
  if (order.vip) {
    return order.base;
  } else if (order.base > 5) {
    return 10;
  }
  return 0;
}

export type Rate = number;

export function memo(value: number) {
  return value * 2;
}
