set -e
export CARGO_TARGET_DIR=$SPIKE_DIR/target-base
for pair in spike:$REPO base:$SPIKE_DIR/base pr:$SPIKE_DIR/pr; do
  name=${pair%%:*}; dir=${pair#*:}
  cd $dir && cargo build --release --lib --features pyo3/extension-module && cp $SPIKE_DIR/target-base/release/libdjango_bolt.so $SPIKE_DIR/so/$name.so && echo "$name OK"
done
