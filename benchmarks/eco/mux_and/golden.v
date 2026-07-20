module top(a, b, c, d, f);
  input a, b, c, d;
  output f;
  and g1(w1, a, b);
  or  g2(w2, w1, c);
  or  g3(f, w2, d);
endmodule
