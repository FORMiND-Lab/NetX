module top(a, b, c, d, f);
  input a, b, c, d;
  output f;
  and g1(w1, a, b);
  buf g2(f, w1);
endmodule
